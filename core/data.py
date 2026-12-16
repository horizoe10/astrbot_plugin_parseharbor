import hashlib
from asyncio import Task, create_task
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar, TypedDict

if TYPE_CHECKING:
    from .document import RichDocument

T = TypeVar("T")


class LazyDownload(Generic[T]):
    """首次消费时启动，可由卡片和全文重复等待同一结果。"""

    def __init__(self, factory: Callable[[], Coroutine[Any, Any, T]]):
        self._factory = factory
        self._task: Task[T] | None = None

    def __await__(self):
        if self._task is None:
            self._task = create_task(self._factory(), name="parser-media")
        return self._task.__await__()

    def done(self) -> bool:
        return self._task is not None and self._task.done()

    def get_name(self) -> str:
        return "parser-media (lazy)"


def repr_path_task(path_task: Path | Task[Path] | LazyDownload[Path]) -> str:
    if isinstance(path_task, Path):
        return f"path={path_task.name}"
    else:
        return f"task={path_task.get_name()}, done={path_task.done()}"


@dataclass(repr=False, slots=True)
class MediaContent:
    path_task: Path | Task[Path] | LazyDownload[Path]

    async def get_path(self) -> Path:
        if isinstance(self.path_task, Path):
            return self.path_task
        self.path_task = await self.path_task
        return self.path_task

    def __repr__(self) -> str:
        prefix = self.__class__.__name__
        return f"{prefix}({repr_path_task(self.path_task)})"


@dataclass(repr=False, slots=True)
class AudioContent(MediaContent):
    """音频内容"""

    duration: float = 0.0


@dataclass(repr=False, slots=True)
class FileContent(MediaContent):
    """文件内容"""

    name: str | None = None
    """文件名"""


@dataclass(repr=False, slots=True)
class VideoContent(MediaContent):
    """视频内容"""

    cover: Path | Task[Path] | LazyDownload[Path] | None = None
    """视频封面"""
    duration: float = 0.0
    """时长 单位: 秒"""

    async def get_cover_path(self) -> Path | None:
        if self.cover is None:
            return None
        if isinstance(self.cover, Path):
            return self.cover
        self.cover = await self.cover
        return self.cover

    @property
    def display_duration(self) -> str:
        minutes = int(self.duration) // 60
        seconds = int(self.duration) % 60
        return f"时长: {minutes}:{seconds:02d}"

    def __repr__(self) -> str:
        repr = f"VideoContent(path={repr_path_task(self.path_task)}"
        if self.cover is not None:
            repr += f", cover={repr_path_task(self.cover)}"
        return repr + ")"


@dataclass(repr=False, slots=True)
class ImageContent(MediaContent):
    """图片内容"""

    pass


@dataclass(repr=False, slots=True, init=False)
class TextContent(MediaContent):
    """文本内容，用于把纯文本作为标准消息项参与发送/合并"""

    text: str

    def __init__(self, text: str):
        MediaContent.__init__(self, Path("."))
        self.text = text

    async def get_path(self) -> Path:
        raise RuntimeError("TextContent does not have a filesystem path")

    def __repr__(self) -> str:
        return f"TextContent(text={self.text})"


@dataclass(repr=False, slots=True)
class DynamicContent(MediaContent):
    """动态内容 视频格式 后续转 gif"""

    gif_path: Path | None = None


@dataclass(repr=False, slots=True)
class GraphicsContent(MediaContent):
    """图文内容 渲染时文字在前 图片在后"""

    text: str | None = None
    """图片前的文本内容"""
    alt: str | None = None
    """图片描述 渲染时居中显示"""

    def __repr__(self) -> str:
        repr = f"GraphicsContent(path={repr_path_task(self.path_task)}"
        if self.text:
            repr += f", text={self.text}"
        if self.alt:
            repr += f", alt={self.alt}"
        return repr + ")"


@dataclass(slots=True)
class Platform:
    """平台信息"""

    name: str
    """ 平台名称 """
    display_name: str
    """ 平台显示名称 """


@dataclass(repr=False, slots=True)
class Author:
    """作者信息"""

    name: str
    """作者名称"""
    avatar: Path | Task[Path] | LazyDownload[Path] | None = None
    """作者头像 URL 或本地路径"""
    description: str | None = None
    """作者个性签名等"""

    async def get_avatar_path(self) -> Path | None:
        if self.avatar is None:
            return None
        if isinstance(self.avatar, Path):
            return self.avatar
        self.avatar = await self.avatar
        return self.avatar

    def __repr__(self) -> str:
        repr = f"Author(name={self.name}"
        if self.avatar:
            repr += f", avatar_{repr_path_task(self.avatar)}"
        if self.description:
            repr += f", description={self.description}"
        return repr + ")"


@dataclass(repr=False, slots=True)
class HotComment:
    """卡片末尾的一条热门评论，replies 是它下面的楼中楼"""

    author: Author
    text: str
    likes: int | None = None
    """点赞数，平台不提供时为空"""
    timestamp: int | None = None
    """发布时间戳, 秒"""
    replies: list["HotComment"] = field(default_factory=list)
    emotes: dict[str, str] = field(default_factory=dict)
    """文字里的平台表情，键是表情在文字里的写法，如 [doge]，值是表情图的地址"""


@dataclass(repr=False, slots=True)
class SendGroup:
    """通用发送分组。sender 按分组顺序执行，但不理解平台语义。"""

    contents: list[MediaContent] = field(default_factory=list)
    force_merge: bool | None = None
    render_card: bool | None = None


@dataclass(repr=False, slots=True)
class ParseResult:
    """完整的解析结果"""

    platform: Platform
    """平台信息"""
    author: Author | None = None
    """作者信息"""
    title: str | None = None
    """标题"""
    text: str | None = None
    """文本内容"""
    timestamp: int | None = None
    """发布时间戳, 秒"""
    url: str | None = None
    """来源链接"""
    contents: list[MediaContent] = field(default_factory=list)
    """媒体内容"""
    send_groups: list[SendGroup] = field(default_factory=list)
    """可选的发送分组；为空时沿用默认发送流程"""
    extra: dict[str, Any] = field(default_factory=dict)
    """额外信息"""
    repost: "ParseResult | None" = None
    """转发的内容"""
    render_image: Path | None = None
    """渲染图片"""
    document: "RichDocument | None" = None
    """文章的统一有序结构；卡片与全文发送共同消费。"""
    comments: list[HotComment] = field(default_factory=list)
    """热门评论，只画在卡片末尾"""
    emotes: dict[str, str] = field(default_factory=dict)
    """标题和正文里的平台表情，键是表情在文字里的写法，如 [doge]，值是表情图的地址。卡片上画成图片"""
    _resource_id: str | None = field(init=False, repr=False)
    """资源 ID"""

    @property
    def header(self) -> str | None:
        """头信息 仅用于 default render"""
        header = self.platform.display_name
        if self.author:
            header += f" @{self.author.name}"
        if self.title:
            header += f" | {self.title}"
        return header

    @property
    def display_url(self) -> str | None:
        return f"链接: {self.url}" if self.url else None

    @property
    def repost_display_url(self) -> str | None:
        return f"原帖: {self.repost.url}" if self.repost and self.repost.url else None

    @property
    def extra_info(self) -> str | None:
        return self.extra.get("info")

    @property
    def video_contents(self) -> list[VideoContent]:
        return [cont for cont in self.contents if isinstance(cont, VideoContent)]

    @property
    def is_video(self) -> bool:
        """以视频为主的内容。文章按正文结构排版，正文里嵌的视频不算"""
        return self.document is None and bool(self.video_contents)

    @property
    def img_contents(self) -> list[ImageContent]:
        return [cont for cont in self.contents if isinstance(cont, ImageContent)]

    @property
    def audio_contents(self) -> list[AudioContent]:
        return [cont for cont in self.contents if isinstance(cont, AudioContent)]

    @property
    def file_contents(self) -> list[FileContent]:
        return [cont for cont in self.contents if isinstance(cont, FileContent)]

    @property
    def dynamic_contents(self) -> list[DynamicContent]:
        return [cont for cont in self.contents if isinstance(cont, DynamicContent)]

    @property
    def graphics_contents(self) -> list[GraphicsContent]:
        return [cont for cont in self.contents if isinstance(cont, GraphicsContent)]

    @property
    def text_contents(self) -> list[TextContent]:
        return [cont for cont in self.contents if isinstance(cont, TextContent)]

    @property
    async def cover_path(self) -> Path | None:
        """获取封面路径"""
        for cont in self.contents:
            if isinstance(cont, VideoContent):
                return await cont.get_cover_path()
        return None

    def formatted_datetime(self, fmt: str = "%Y-%m-%d %H:%M:%S") -> str | None:
        """格式化时间戳"""
        return (
            datetime.fromtimestamp(self.timestamp).strftime(fmt)
            if self.timestamp is not None
            else None
        )

    def __repr__(self) -> str:
        return (
            f"platform: {self.platform.display_name}, "
            f"timestamp: {self.timestamp}, "
            f"title: {self.title}, "
            f"text: {self.text}, "
            f"url: {self.url}, "
            f"author: {self.author}, "
            f"contents: {self.contents}, "
            f"extra: {self.extra}, "
            f"repost: <<<<<<<{self.repost}>>>>>>, "
            f"render_image: {self.render_image.name if self.render_image else 'None'}"
        )

    def __post_init__(self):
        object.__setattr__(self, "_resource_id", None)

    def get_resource_id(self) -> str:
        """
        轻量、稳定、无 IO 的资源指纹
        用于判断是否为同一渲染输入
        """
        if self._resource_id is not None:
            return self._resource_id

        h = hashlib.blake2b(digest_size=8)

        def add(v: object | None):
            if v is not None:
                h.update(str(v).encode("utf-8"))
            h.update(b"|")

        add(self.platform.name)
        add(self.url)
        add(self.timestamp)
        if self.author:
            add(self.author.name)

        # ---------- 内容结构 ----------
        add(len(self.contents))
        for cont in self.contents:
            add(cont.__class__.__name__)

            # 子类补充（仍然是 O(1)）
            if isinstance(cont, VideoContent):
                add(cont.duration)
            elif isinstance(cont, AudioContent):
                add(cont.duration)
            elif isinstance(cont, FileContent):
                add(cont.name)
            elif isinstance(cont, GraphicsContent):
                add(cont.text)
                add(cont.alt)
            elif isinstance(cont, TextContent):
                add(cont.text)

        add(len(self.send_groups))
        for group in self.send_groups:
            add(group.force_merge)
            add(group.render_card)
            add(len(group.contents))
            for cont in group.contents:
                add(cont.__class__.__name__)
                if isinstance(cont, VideoContent):
                    add(cont.duration)
                elif isinstance(cont, AudioContent):
                    add(cont.duration)
                elif isinstance(cont, FileContent):
                    add(cont.name)
                elif isinstance(cont, GraphicsContent):
                    add(cont.text)
                    add(cont.alt)
                elif isinstance(cont, TextContent):
                    add(cont.text)

        # ---------- 转发 ----------
        if self.repost:
            add(self.repost.get_resource_id())
        if self.document:
            add(self.document.source_kind)
            add(self.document.source_url)
            add(len(self.document.blocks))
            for block in self.document.blocks:
                add(block.__class__.__name__)

        self._resource_id = h.hexdigest()
        return self._resource_id


class ParseResultKwargs(TypedDict, total=False):
    title: str | None
    text: str | None
    contents: list[MediaContent]
    send_groups: list[SendGroup]
    timestamp: int | None
    url: str | None
    author: Author | None
    extra: dict[str, Any]
    repost: ParseResult | None
    document: "RichDocument | None"
    comments: list[HotComment]
    emotes: dict[str, str]
