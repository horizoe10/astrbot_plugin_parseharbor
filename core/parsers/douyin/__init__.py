import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse

import msgspec
from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar

from astrbot.api import logger

from ...config import PluginConfig
from ...cookie import CookieJar
from ..base import (
    BaseParser,
    Downloader,
    ParseException,
    Platform,
    classify_http_status,
    handle,
)
from .web_note import ac_signature, extract_image_video_ids

if TYPE_CHECKING:
    from ...data import ParseResult


@dataclass(slots=True)
class ProbedVideo:
    url: str
    size: int
    headers: dict[str, str]


class DouyinParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="douyin", display_name="抖音")
    PLAY_RATIOS: ClassVar[tuple[str, ...]] = ("1080p", "720p", "540p", "360p")
    TTWID_REGISTER_URL: ClassVar[str] = (
        "https://ttwid.bytedance.com/ttwid/union/register/"
    )
    WEB_USER_AGENT: ClassVar[str] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    )
    WEB_PAGE_MAX_BYTES: ClassVar[int] = 8 * 1024 * 1024

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.douyin
        self.cookiejar = CookieJar(config, self.mycfg, domain="douyin.com")
        self._set_cookies()

    def _set_cookies(self, cookies_str: str = ""):
        """设置cookie到请求头"""
        cookies_str = cookies_str or self.cookiejar.cookies_str
        if cookies_str:
            self.ios_headers["Cookie"] = cookies_str
            self.android_headers["Cookie"] = cookies_str

    def _sync_headers_for_url(self, url: str) -> dict[str, str]:
        headers = self.ios_headers.copy()
        headers.pop("Cookie", None)
        if cookies_str := self.cookiejar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookies_str
        elif self._is_iesdouyin_url(url):
            if cookies_str := self.cookiejar.get_cookie_header(domain="iesdouyin.com"):
                headers["Cookie"] = cookies_str
        return headers

    @staticmethod
    def _is_iesdouyin_url(url: str) -> bool:
        hostname = urlparse(url).hostname or ""
        return hostname == "iesdouyin.com" or hostname.endswith(".iesdouyin.com")

    def _has_ttwid(self) -> bool:
        cookies = self.cookiejar.get(domain="iesdouyin.com") or {}
        return bool(cookies.get("ttwid"))

    # https://v.douyin.com/_2ljF4AmKL8
    @handle("v.douyin", r"v\.douyin\.com/[a-zA-Z0-9_\-]+")
    @handle("jx.douyin", r"jx\.douyin\.com/[a-zA-Z0-9_\-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url)

    # https://www.douyin.com/video/7521023890996514083
    # https://www.douyin.com/note/7469411074119322899
    @handle("aweme_id", r"aweme_id[=:/\s]+(?P<vid>\d{10,})")
    @handle("aweme", r"aweme/(?P<vid>\d{10,})")
    @handle("douyin", r"douyin\.com/(?P<ty>video|note)/(?P<vid>\d+)")
    @handle("iesdouyin", r"iesdouyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)")
    @handle("m.douyin", r"m\.douyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)")
    # https://jingxuan.douyin.com/m/video/7574300896016862490?app=yumme&utm_source=copy_link
    @handle(
        "jingxuan.douyin",
        r"jingxuan\.douyin.com/m/(?P<ty>slides|video|note)/(?P<vid>\d+)",
    )
    async def _parse_douyin(self, searched: re.Match[str]):
        ty = searched.groupdict().get("ty") or "video"
        vid = searched.group("vid")
        logger.debug(f"[抖音] 解析类型: {ty}, ID: {vid}")
        # 图集 slides 接口已不再返回数据；笔记分享页包含同样的图片和实况视频。
        if ty == "slides":
            ty = "note"

        await self.ensure_ttwid()
        share_url = self._build_iesdouyin_url(ty, vid)
        logger.debug(f"[抖音] 使用 canonical share 页解析: {share_url}")
        return await self.parse_video(share_url, vid)

    # 纯数字作品 ID 只是推测匹配；没有对应作品时按普通消息处理，不向用户报错。
    @handle("", r"(?<![A-Za-z0-9_/=:%?&.-])(?P<vid>\d{18,20})(?!\d)")
    async def _parse_bare_id(self, searched: re.Match[str]):
        try:
            return await self._parse_douyin(searched)
        except ParseException as e:
            if e.code in {"removed", "data_changed"}:
                raise ParseException("纯数字未对应抖音作品", code="ignored") from e
            raise

    @staticmethod
    def _build_iesdouyin_url(ty: str, vid: str) -> str:
        return f"https://www.iesdouyin.com/share/{ty}/{vid}/"

    @staticmethod
    def _build_m_douyin_url(ty: str, vid: str) -> str:
        return f"https://m.douyin.com/share/{ty}/{vid}/"

    async def ensure_ttwid(self) -> None:
        if self._has_ttwid():
            return

        logger.debug("[抖音] 当前缺少匿名 ttwid，尝试注册")
        headers = self.ios_headers.copy()
        headers.update(
            {
                "Content-Type": "application/json",
                "Referer": "https://www.iesdouyin.com/",
            }
        )
        payload = {
            "region": "cn",
            "aid": 1768,
            "needFid": False,
            "service": "www.iesdouyin.com",
            "union": True,
            "fid": "",
        }
        try:
            async with self.session.post(
                self.TTWID_REGISTER_URL,
                json=payload,
                headers=headers,
            ) as resp:
                if resp.status >= 400:
                    raise ParseException(
                        f"ttwid register status: {resp.status}",
                        code=classify_http_status(resp.status),
                    )
                set_cookie_headers = resp.headers.getall("Set-Cookie", [])
                self.cookiejar.update_from_response(set_cookie_headers)
                self._set_cookies()
                body = await resp.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as e:
            raise ParseException("ttwid register failed", code="network") from e

        if not isinstance(body, dict):
            raise ParseException("ttwid register returned invalid body", code="data_changed")

        if callback_url := body.get("redirect_url"):
            callback_headers = self._sync_headers_for_url(callback_url)
            callback_headers["Referer"] = "https://www.iesdouyin.com/"
            try:
                async with self.session.get(
                    callback_url,
                    headers=callback_headers,
                    allow_redirects=False,
                ) as resp:
                    if resp.status >= 400:
                        raise ParseException(
                            f"ttwid callback status: {resp.status}",
                            code=classify_http_status(resp.status),
                        )
                    set_cookie_headers = resp.headers.getall("Set-Cookie", [])
                    self.cookiejar.update_from_response(set_cookie_headers)
                    self._set_cookies()
            except (ClientError, TimeoutError) as e:
                raise ParseException("ttwid callback failed", code="network") from e

        if not self._has_ttwid():
            raise ParseException("ttwid register returned no cookie", code="access_limited")

    async def parse_with_redirect(self, url: str) -> "ParseResult":
        """先重定向再解析，并更新 cookies"""
        logger.debug(f"[抖音] 短链重定向请求: {url}")
        async with self.session.get(
            url, headers=self.ios_headers, allow_redirects=False
        ) as resp:
            logger.debug(f"[抖音] 短链重定向响应状态码: {resp.status}")
            # 从响应中提取 Set-Cookie 并更新
            set_cookie_headers = resp.headers.getall("Set-Cookie", [])
            self.cookiejar.update_from_response(set_cookie_headers)
            self._set_cookies()

            # 只有在状态码是重定向状态码时才获取 Location
            redirect_url = url
            if resp.status in (301, 302, 303, 307, 308):
                redirect_url = resp.headers.get("Location", url)
                logger.debug(f"[抖音] 重定向到: {redirect_url}")

        if redirect_url == url:
            raise ParseException("短链接没有跳转目标", code="link_invalid")

        keyword, searched = self.search_url(redirect_url)
        return await self.parse(keyword, searched)

    async def parse_video(self, url: str, aweme_id: str | None = None):
        await self.ensure_ttwid()
        share_headers = self._sync_headers_for_url(url)
        async with self.session.get(
            url, headers=share_headers, allow_redirects=False
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                # 分享页跳走通常意味着作品不存在或被限制访问。
                raise ParseException(f"share page redirect {resp.status}", code="removed")
            if resp.status != 200:
                raise ParseException(
                    f"share page status: {resp.status}",
                    code=classify_http_status(resp.status),
                )
            text = await resp.text()
            set_cookie_headers = resp.headers.getall("Set-Cookie", [])
            self.cookiejar.update_from_response(set_cookie_headers)
            self._set_cookies()

        pattern = re.compile(
            pattern=r"window\._ROUTER_DATA\s*=\s*(.*?)</script>",
            flags=re.DOTALL,
        )
        matched = pattern.search(text)

        if not matched or not matched.group(1):
            logger.debug("[抖音] 未在HTML中找到 window._ROUTER_DATA")
            if any(token in text for token in ("验证码", "captcha", "verify", "安全验证")):
                raise ParseException("share page requires verification", code="access_limited")
            raise ParseException("can't find _ROUTER_DATA in html", code="data_changed")

        logger.debug("[抖音] 成功提取 window._ROUTER_DATA")

        from .video import RouterData

        video_data = msgspec.json.decode(
            matched.group(1).strip(), type=RouterData
        ).video_data
        logger.debug(
            f"[抖音] 解析成功 - 作者: {video_data.author.nickname}, 描述: {(video_data.desc or '')[:50]}..."
        )
        # 使用新的简洁构建方式
        contents = []

        # 添加图片内容
        if entries := video_data.image_entries:
            logger.debug(f"[抖音] 检测到图文内容，图片数量: {len(entries)}")
            entries = await self._attach_web_image_videos(entries, aweme_id)
            media_headers = self._build_media_headers("https://www.douyin.com/")
            # 动图/实况图按原位置以视频发送，静态图片保持原样。
            for image_url, dynamic_url in entries:
                if dynamic_url:
                    contents.extend(
                        self.create_dynamic_contents([dynamic_url], headers=media_headers)
                    )
                elif image_url:
                    contents.extend(
                        self.create_image_contents([image_url], headers=self.ios_headers)
                    )

        # 添加视频内容
        elif video_data.video:
            cover_url = video_data.cover_url
            duration = int(video_data.video.duration) if video_data.video else 0
            logger.debug(f"[抖音] 检测到视频内容，时长: {duration}秒")
            video_headers = self._build_media_headers(url)
            video_url = None
            if play_token := video_data.play_token:
                try:
                    probed = await self.probe_video_url(play_token, url)
                    video_url = probed.url
                    video_headers = probed.headers
                    logger.debug(
                        f"[抖音] play 端点探测成功，文件大小: {probed.size} 字节"
                    )
                except ParseException as e:
                    logger.warning(f"[抖音] play 端点探测失败，回退 play_addr: {e}")
            video_url = video_url or video_data.video_url
            if video_url:
                contents.append(
                    self.create_video_content(
                        video_url, cover_url, duration, headers=video_headers
                    )
                )

        # 构建作者
        author = self.create_author(
            video_data.author.nickname, video_data.avatar_url, headers=self.ios_headers
        )

        return self.result(
            title=video_data.desc or None,
            author=author,
            contents=contents,
            timestamp=video_data.create_time,
        )

    @staticmethod
    def _build_play_url(video_id: str, ratio: str) -> str:
        return (
            f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_id}&ratio={ratio}"
        )

    async def _attach_web_image_videos(
        self,
        entries: list[tuple[str | None, str | None]],
        aweme_id: str | None,
    ) -> list[tuple[str | None, str | None]]:
        """分享页只给静态帧时，从网页版笔记页补齐每张动图的视频地址。"""
        if not aweme_id or any(dynamic for _, dynamic in entries):
            return entries
        try:
            video_ids = await self._fetch_web_image_video_ids(aweme_id)
        except (ParseException, ClientError, TimeoutError) as e:
            logger.warning(f"[抖音] 网页版动图数据获取失败，按静态图片发送: {e}")
            return entries
        if len(video_ids) != len(entries):
            logger.warning(
                f"[抖音] 网页版图片数量 {len(video_ids)} 与分享页 {len(entries)} 不一致，按静态图片发送"
            )
            return entries
        if dynamic_count := sum(1 for video_id in video_ids if video_id):
            logger.debug(f"[抖音] 网页版补齐动图视频 {dynamic_count} 个")
        return [
            (image_url, self._build_play_url(video_id, "720p") if video_id else None)
            for (image_url, _), video_id in zip(entries, video_ids)
        ]

    async def _fetch_web_image_video_ids(self, aweme_id: str) -> list[str | None]:
        url = f"https://www.douyin.com/note/{aweme_id}"
        # 独立的无 Cookie 会话：残留的校验 Cookie 会让后续请求被要求验证码。
        async with ClientSession(
            proxy=self.proxy,
            timeout=ClientTimeout(total=self.cfg.network.common_timeout),
            cookie_jar=DummyCookieJar(),
        ) as session:
            html, nonce = await self._fetch_web_note(session, url)
            try:
                return extract_image_video_ids(html, aweme_id)
            except ParseException:
                if not nonce:
                    raise
            # 首次访问只返回匿名校验页，按页面下发的 nonce 计算签名后重新请求。
            signature = ac_signature(url, nonce, self.WEB_USER_AGENT, int(time.time()))
            html, _ = await self._fetch_web_note(
                session, url, cookie=f"__ac_nonce={nonce}; __ac_signature={signature}"
            )
            return extract_image_video_ids(html, aweme_id)

    async def _fetch_web_note(
        self, session: ClientSession, url: str, cookie: str | None = None
    ) -> tuple[str, str | None]:
        headers = {
            "User-Agent": self.WEB_USER_AGENT,
            "Referer": "https://www.douyin.com/",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if cookie:
            headers["Cookie"] = cookie
        async with session.get(url, headers=headers, allow_redirects=False) as resp:
            if resp.status != 200:
                raise ParseException(
                    f"web note page status: {resp.status}",
                    code=classify_http_status(resp.status),
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                total += len(chunk)
                if total > self.WEB_PAGE_MAX_BYTES:
                    raise ParseException("web note page too large", code="data_changed")
                chunks.append(chunk)
            raw = b"".join(chunks)
            nonce = resp.cookies.get("__ac_nonce")
            logger.debug(
                f"[抖音] 网页版笔记页响应 {len(raw)} 字节，匿名校验: {'是' if nonce else '否'}"
            )
            return raw.decode("utf-8", "replace"), nonce.value if nonce else None

    def _build_media_headers(self, referer: str) -> dict[str, str]:
        headers = self.ios_headers.copy()
        headers.pop("Cookie", None)
        headers["Referer"] = referer
        return headers

    async def probe_video_url(self, video_id: str, referer: str) -> ProbedVideo:
        probed_by_size: dict[int, ProbedVideo] = {}

        for ratio in self.PLAY_RATIOS:
            play_url = self._build_play_url(video_id, ratio)
            headers = self._build_media_headers(referer)
            headers["Range"] = "bytes=0-1"
            try:
                async with self.session.get(
                    play_url,
                    headers=headers,
                    allow_redirects=True,
                ) as resp:
                    if resp.status >= 400:
                        logger.debug(
                            f"[抖音] ratio={ratio} 探测失败，状态码: {resp.status}"
                        )
                        continue
                    size = self._extract_response_size(resp.headers)
                    if size <= 0:
                        logger.debug(f"[抖音] ratio={ratio} 未拿到有效文件大小")
                        continue
                    final_url = str(resp.url)
            except (ClientError, TimeoutError) as e:
                logger.debug(f"[抖音] ratio={ratio} 探测请求失败: {e}")
                continue

            probed_by_size.setdefault(
                size, ProbedVideo(final_url, size, self._build_media_headers(referer))
            )

        if not probed_by_size:
            raise ParseException("can't probe play endpoint")

        return max(probed_by_size.values(), key=lambda item: item.size)

    @staticmethod
    def _extract_response_size(headers) -> int:
        if content_range := headers.get("Content-Range"):
            if matched := re.search(r"/(\d+)\s*$", content_range):
                return int(matched.group(1))
        if content_length := headers.get("Content-Length"):
            try:
                return int(content_length)
            except ValueError:
                return 0
        return 0
