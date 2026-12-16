"""Parser 基类定义"""

from abc import ABC
from asyncio import Task, TimeoutError, sleep, wait_for
from collections.abc import Callable, Coroutine
from pathlib import Path
from re import Match, Pattern, compile
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, cast

import msgspec
from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout
from typing_extensions import Unpack

from astrbot.api import logger

from ..config import ParserItem, PluginConfig
from ..constants import ANDROID_HEADER, COMMON_HEADER, IOS_HEADER
from ..data import (
    AudioContent,
    Author,
    DynamicContent,
    FileContent,
    GraphicsContent,
    HotComment,
    ImageContent,
    LazyDownload,
    ParseResult,
    ParseResultKwargs,
    Platform,
    VideoContent,
)
from ..download import Downloader
from ..exception import ParseException, RedirectException

T = TypeVar("T", bound="BaseParser")
HandlerFunc = Callable[[T, Match[str]], Coroutine[Any, Any, ParseResult]]
KeyPatterns = list[tuple[str, Pattern[str]]]

_KEY_PATTERNS = "_key_patterns"

HOT_COMMENT_LIMIT = 3
"""卡片末尾最多放几条热门评论"""
COMMENT_REPLY_LIMIT = 2
"""每条热门评论最多带几条楼中楼"""
COMMENT_TIMEOUT = 8
"""取热门评论最多等待的秒数"""


def classify_http_status(status: int) -> str:
    """把平台 HTTP 状态转换为面向用户的失败分类。"""
    if status in {404, 410}:
        return "removed"
    if status in {401}:
        return "login_required"
    if status in {403, 412, 429}:
        return "rate_limited"
    return "network"


def translate_parser_error(exc: Exception) -> ParseException | None:
    """把各平台共有的数据结构变化和网络失败归类；未知异常保持原样以便排查。"""
    if isinstance(exc, ParseException):
        return None
    if isinstance(exc, (msgspec.ValidationError, msgspec.DecodeError, KeyError, IndexError)):
        return ParseException("平台数据结构不符合预期", code="data_changed")
    if isinstance(exc, ClientResponseError):
        return ParseException(f"平台请求状态 {exc.status}", code=classify_http_status(exc.status))
    if isinstance(exc, (ClientError, TimeoutError, ConnectionError)):
        return ParseException("平台请求失败", code="network")
    return None


# 注册处理器装饰器
def handle(keyword: str, pattern: str):
    """注册处理器装饰器"""

    def decorator(func: HandlerFunc[T]) -> HandlerFunc[T]:
        if not hasattr(func, _KEY_PATTERNS):
            setattr(func, _KEY_PATTERNS, [])

        key_patterns: KeyPatterns = getattr(func, _KEY_PATTERNS)
        key_patterns.append((keyword, compile(pattern)))

        return func

    return decorator


class BaseParser:
    """所有平台 Parser 的抽象基类

    子类必须实现：
    - platform: 平台信息（包含名称和显示名称)
    """

    _registry: ClassVar[list[type["BaseParser"]]] = []
    """ 存储所有已注册的 Parser 类 """

    platform: ClassVar[Platform]
    """ 平台信息（包含名称和显示名称） """

    if TYPE_CHECKING:
        _key_patterns: ClassVar[KeyPatterns]
        _handlers: ClassVar[dict[str, HandlerFunc]]

    def __init__(self, config: PluginConfig, downloader: Downloader):
        self.headers = COMMON_HEADER.copy()
        self.ios_headers = IOS_HEADER.copy()
        self.android_headers = ANDROID_HEADER.copy()
        self.cfg = config
        self.data_dir = self.cfg.data_dir
        self.downloader = downloader
        self._session: ClientSession | None = None

    @property
    def proxy(self) -> str | None:
        try:
            parser_cfg: ParserItem = getattr(
                self.cfg.parser, self.__class__.platform.name
            )
            return self.cfg.proxy if parser_cfg.use_proxy else None
        except AttributeError:
            return None

    def __init_subclass__(cls, **kwargs):
        """自动注册子类到 _registry"""
        super().__init_subclass__(**kwargs)
        if ABC not in cls.__bases__:  # 跳过抽象类
            BaseParser._registry.append(cls)

        cls._handlers = {}
        cls._key_patterns = []

        # 获取所有被 handle 装饰的方法
        for attr_name in dir(cls):
            attr = getattr(cls, attr_name)
            if callable(attr) and hasattr(attr, _KEY_PATTERNS):
                key_patterns: KeyPatterns = getattr(attr, _KEY_PATTERNS)
                handler = cast(HandlerFunc, attr)
                for keyword, pattern in key_patterns:
                    cls._handlers[keyword] = handler
                    cls._key_patterns.append((keyword, pattern))

        # 按关键字长度降序排序
        cls._key_patterns.sort(key=lambda x: -len(x[0]))

    @classmethod
    def get_all_subclass(cls) -> list[type["BaseParser"]]:
        """获取所有已注册的 Parser 类"""
        return cls._registry

    @property
    def session(self) -> ClientSession:
        """获取当前实例的 session，惰性创建"""
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                proxy=self.proxy, timeout=ClientTimeout(total=self.cfg.network.common_timeout)
            )
        return self._session

    async def close_session(self) -> None:
        """关闭当前实例的 session"""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def parse(self, keyword: str, searched: Match[str]) -> ParseResult:
        """解析 URL 提取信息

        Args:
            keyword: 关键词
            searched: 正则表达式匹配对象，由平台对应的模式匹配得到

        Returns:
            ParseResult: 解析结果

        Raises:
            ParseException: 解析失败时抛出
        """
        try:
            return await self._handlers[keyword](self, searched)
        except Exception as exc:
            translated = translate_parser_error(exc)
            if translated is None:
                raise
            raise translated from exc

    async def parse_with_redirect(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> ParseResult:
        """先重定向再解析"""
        redirect_url = await self.get_redirect_url(url, headers=headers or self.headers)

        if redirect_url == url:
            raise ParseException("短链接没有跳转目标", code="link_invalid")

        keyword, searched = self.search_url(redirect_url)
        return await self.parse(keyword, searched)

    @classmethod
    def search_url(cls, url: str) -> tuple[str, Match[str]]:
        """搜索 URL 匹配模式"""
        for keyword, pattern in cls._key_patterns:
            if keyword not in url:
                continue
            if searched := pattern.search(url):
                return keyword, searched
        raise ParseException("跳转目标不是支持的页面类型", code="unsupported_page")

    @classmethod
    def result(cls, **kwargs: Unpack[ParseResultKwargs]) -> ParseResult:
        """构建解析结果"""
        return ParseResult(platform=cls.platform, **kwargs)

    async def hot_comments(
        self, fetch: Callable[[], Coroutine[Any, Any, list[HotComment]]], *, video: bool = False
    ) -> list[HotComment]:
        """取卡片末尾的热门评论，条数和楼中楼数量裁到上限。

        评论只画在卡片上，卡片或热门评论的开关关着时不发请求。video 表示这条内容以视频为主，
        平台开了“有视频时不发卡片”时同样不发请求。
        评论是附加内容，请求失败或超时时返回空列表，解析照常完成。
        """
        delivery = self.cfg.delivery
        parser_cfg: ParserItem = getattr(self.cfg.parser, self.platform.name)
        sends_card = delivery.media_card_enabled and parser_cfg.send_card
        video_replaces_card = video and parser_cfg.send_media and parser_cfg.skip_card_for_video
        if not (sends_card and delivery.card_hot_comments) or video_replaces_card:
            return []
        try:
            comments = await wait_for(fetch(), COMMENT_TIMEOUT)
        except Exception as exc:
            logger.debug(f"[{self.platform.name}] 热门评论获取失败: {exc!r}")
            return []
        comments = comments[:HOT_COMMENT_LIMIT]
        for comment in comments:
            del comment.replies[COMMENT_REPLY_LIMIT:]
        return comments

    async def get_redirect_url(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> str:
        """获取重定向后的 URL, 单次重定向"""
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        headers = headers or COMMON_HEADER.copy()
        retries = self.cfg.network.download_retry_times
        for attempt in range(retries + 1):
            try:
                async with self.session.get(
                    url, headers=headers, allow_redirects=False, proxy=self.proxy
                ) as resp:
                    if resp.status >= 400:
                        raise ClientError(f"redirect check {resp.status} {resp.reason}")
                    return resp.headers.get("Location", url)
            except (ClientError, TimeoutError):
                if attempt < retries:
                    await sleep(1 + attempt)
                    continue
                raise RedirectException()
        raise RedirectException()

    async def get_final_url(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> str:
        """获取重定向后的 URL, 允许多次重定向"""
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        headers = headers or COMMON_HEADER.copy()
        retries = 2
        for attempt in range(retries + 1):
            try:
                async with self.session.get(
                    url, headers=headers, allow_redirects=True, proxy=self.proxy
                ) as resp:
                    if resp.status >= 400:
                        raise ClientError(
                            f"final url check {resp.status} {resp.reason}"
                        )
                    return str(resp.url)
            except (ClientError, TimeoutError):
                if attempt < retries:
                    await sleep(1 + attempt)
                    continue
                raise RedirectException()
        raise RedirectException()

    def create_author(
        self,
        name: str,
        avatar_url: str | None = None,
        description: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        """创建作者对象"""

        avatar_task = None
        if avatar_url:
            avatar_task = self.downloader.download_img(
                avatar_url, headers=headers or self.headers, proxy=self.proxy
            )
        return Author(name=name, avatar=avatar_task, description=description)

    def create_video_content(
        self,
        url_or_task: str | Task[Path] | LazyDownload[Path],
        cover_url: str | None = None,
        duration: float = 0.0,
        headers: dict[str, str] | None = None,
    ):
        """创建视频内容"""
        cover_task = None
        if cover_url:
            cover_task = self.downloader.download_img(
                cover_url, headers=headers or self.headers, proxy=self.proxy
            )
        if isinstance(url_or_task, str):
            url_or_task = self.downloader.download_video(
                url_or_task, headers=headers or self.headers, proxy=self.proxy
            )

        return VideoContent(url_or_task, cover_task, duration)

    def create_video_content_by_task(
        self,
        path_task: Task[Path] | LazyDownload[Path],
        cover_url: str | None = None,
        duration: float = 0.0,
        headers: dict[str, str] | None = None,
    ):
        """创建视频内容，允许调用方自行决定下载任务实现"""
        cover_task = None
        if cover_url:
            cover_task = self.downloader.download_img(
                cover_url, headers=headers or self.headers, proxy=self.proxy
            )
        return VideoContent(path_task, cover_task, duration)

    def create_image_contents(
        self,
        image_urls: list[str],
        headers: dict[str, str] | None = None,
    ):
        """创建图片内容列表"""
        contents: list[ImageContent] = []
        for url in image_urls:
            task = self.downloader.download_img(
                url, headers=headers or self.headers, proxy=self.proxy
            )
            contents.append(ImageContent(task))
        return contents

    def create_dynamic_contents(
        self,
        dynamic_urls: list[str],
        headers: dict[str, str] | None = None,
    ):
        """创建动态图片内容列表"""
        contents: list[DynamicContent] = []
        for url in dynamic_urls:
            task = self.downloader.download_video(
                url, headers=headers or self.headers, proxy=self.proxy
            )
            contents.append(DynamicContent(task))
        return contents

    def create_audio_content(
        self,
        url_or_task: str | Task[Path] | LazyDownload[Path],
        duration: float = 0.0,
        headers: dict[str, str] | None = None,
    ):
        """创建音频内容"""
        if isinstance(url_or_task, str):
            url_or_task = self.downloader.download_audio(
                url_or_task, headers=headers or self.headers, proxy=self.proxy
            )

        return AudioContent(url_or_task, duration)

    def create_graphics_content(
        self,
        image_url: str,
        text: str | None = None,
        alt: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        """创建图文内容 图片不能为空 文字可空 渲染时文字在前 图片在后"""
        image_task = self.downloader.download_img(
            image_url, headers=headers or self.headers, proxy=self.proxy
        )
        return GraphicsContent(image_task, text, alt)

    def create_file_content(
        self,
        url_or_task: str | Task[Path] | LazyDownload[Path],
        name: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        """创建文件内容"""
        if isinstance(url_or_task, str):
            url_or_task = self.downloader.download_file(
                url_or_task,
                headers=headers or self.headers,
                file_name=name,
                proxy=self.proxy,
            )

        return FileContent(url_or_task)
