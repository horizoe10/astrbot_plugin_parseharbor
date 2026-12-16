"""卡片渲染。

首页顶部是一块满幅封面，色场用平台主色，B站是粉色，小黑盒是黑灰。平台色上盖一层上浅下深的灰色磨砂层，顶端带一道淡淡的白色反光，右下角有一团柔和的高光。
视频的封面图统一放进与卡片同宽的 16:9 图区，横幅的铺满图区，下缘渐隐到色场，更方或竖幅的缩小后居中，两侧空出色场。
图文内容用第一张图当封面图，等比放大到铺满图区，正文里的图片照常排。
封面上依次是平台标志和平台名、发布时间、题名和作者，标志是透明底的白色图形。白色内页的顶边是圆角，压在封面上，向下一直铺到页底。
题名、正文和界面文字都用鸿蒙字体，内页的小标题色条、圆点和播放键沿用本卡封面的颜色。
正文之后是热门评论，最多三条，每条带头像、时间和点赞数，下面最多跟两条楼中楼。
正文和评论里的平台表情画成表情图，比汉字略大。
长卡按块分页，续页顶部是同色的窄条，写平台名和标题。页脚一道细线，左侧署「解析港湾」，多页时右侧标页码。
"""

import asyncio
import math
import re
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache, wraps
from io import BytesIO
from pathlib import Path
from typing import ClassVar, ParamSpec, TypeVar

import aiofiles
from apilmoji import Apilmoji, EmojiCDNSource
from apilmoji.core import get_font_height
from apilmoji.helper import UNICODE_EMOJI_SET, NodeType, contains_emoji, parse_lines
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from astrbot.api import logger

from .config import PluginConfig
from .data import Author, GraphicsContent, HotComment, MediaContent, ParseResult, TextContent
from .document import (
    DividerBlock,
    HeadingBlock,
    ImageBlock,
    LinkInline,
    ListBlock,
    ParagraphBlock,
    QuoteBlock,
    UnsupportedBlock,
    block_text,
    iter_delivery_blocks,
)
from .download import Downloader

P = ParamSpec("P")
T = TypeVar("T")

Color = tuple[int, int, int]
ColorAlpha = tuple[int, int, int, int]
PILImage = Image.Image

WHITE: Color = (255, 255, 255)
FROST_TINT: Color = (116, 120, 128)
FROST_SHADE: Color = (60, 64, 72)
"""盖在平台色上的灰色磨砂层，上端的浅灰和下端的深灰"""

EMOTE_FIRST, EMOTE_LAST = "\U000F0000", "\U000FFFFD"
"""平台表情排版时换成补充私用区里的字符，一个表情只占一个字符，换行和截断不会把它拆开"""
EMOTE_SCALE = 1.3
"""平台表情在行内占的宽度与字号之比"""
EMOTE_FILL = 0.88
"""表情图边长占行内宽度的比例。图比汉字略大，与各平台评论区里的比例接近，左右留出与前后文字的间隔"""


def is_emote(text: str) -> bool:
    """text 是不是排版时代表一个平台表情的私用区字符"""
    return len(text) == 1 and EMOTE_FIRST <= text <= EMOTE_LAST


def suppress_exception(
    func: Callable[P, T],
) -> Callable[P, T | None]:
    """装饰器：捕获所有异常并返回 None"""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return func(*args, **kwargs)
        except Exception as e:
            logger.debug(f"函数 {func.__name__} 执行失败: {e}")
            return None

    return wrapper


def suppress_exception_async(
    func: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T | None]]:
    """装饰器：捕获所有异常并返回 None"""

    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            logger.debug(f"函数 {func.__name__} 执行失败: {e}")
            return None

    return wrapper


def supersampled(size: tuple[int, int], paint: Callable[[ImageDraw.ImageDraw, int], None]) -> PILImage:
    """按 4 倍尺寸绘制后缩小，让小图形边缘平滑"""
    scale = 4
    canvas = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
    paint(ImageDraw.Draw(canvas), scale)
    return canvas.resize(size, Image.Resampling.LANCZOS)


def blend(base: Color, top: Color, alpha: float) -> Color:
    """把 top 以 alpha 的不透明度叠在 base 上。画布不透明，半透明的文字和线条先混成实色再画"""
    return tuple(round(below + (above - below) * alpha) for below, above in zip(base, top))


@dataclass(eq=False, frozen=True, slots=True)
class FontInfo:
    """字体信息数据类"""

    font: ImageFont.FreeTypeFont
    line_height: int
    cjk_width: int

    def __hash__(self) -> int:
        """实现哈希方法以支持 @lru_cache"""
        return hash((id(self.font), self.line_height, self.cjk_width))

    @lru_cache(maxsize=400)
    def get_char_width(self, char: str) -> int:
        """获取字符宽度，使用缓存优化"""
        return int(self.font.getlength(char))

    def get_char_width_fast(self, char: str) -> int:
        """汉字和表情按字号宽度计算，表情宽度与 apilmoji 绘制时一致。平台表情按表情图的边长计算"""
        if "\u4e00" <= char <= "\u9fff" or char in UNICODE_EMOJI_SET:
            return self.cjk_width
        if is_emote(char):
            return self.emote_width
        return self.get_char_width(char)

    def get_text_width(self, text: str) -> int:
        """计算文本宽度（像素）"""
        return sum(self.get_char_width_fast(char) for char in text)

    @property
    def emote_width(self) -> int:
        """平台表情在行内占的宽度"""
        return round(self.cjk_width * EMOTE_SCALE)


@dataclass(frozen=True, slots=True)
class CardEmotes:
    """正在渲染的这张卡片里的平台表情"""

    chars: dict[str, str] = field(default_factory=dict)
    """表情在文字里的写法对应的私用区字符"""
    images: dict[str, PILImage] = field(default_factory=dict)
    """私用区字符对应的表情图"""
    pattern: re.Pattern[str] | None = None
    """匹配所有写法的正则，没有表情时为空"""


CARD_EMOTES: ContextVar[CardEmotes] = ContextVar("card_emotes", default=CardEmotes())
"""渲染器由各个会话共用，每次渲染的表情放在各自的上下文里"""


@dataclass(eq=False, frozen=True, slots=True)
class FontSet:
    """各角色字体。题名、小标题、正文和平台名、作者、时间、注记等界面文字都用鸿蒙字体，靠字重和字号区分"""

    platform_font: FontInfo
    meta_font: FontInfo
    title_font: FontInfo
    title_medium_font: FontInfo
    title_small_font: FontInfo
    author_font: FontInfo
    lead_font: FontInfo
    running_font: FontInfo
    heading_font: FontInfo
    subheading_font: FontInfo
    byline_font: FontInfo
    text_font: FontInfo
    quote_font: FontInfo
    link_font: FontInfo
    extra_font: FontInfo
    reply_font: FontInfo
    footer_font: FontInfo
    indicator_font: FontInfo
    mark_font: ImageFont.FreeTypeFont
    """段首几何记号，只取字形"""


@dataclass(frozen=True, slots=True)
class Tones:
    """一张卡的色调，取平台主色。封面色场的底色从左上的 light 渐变到右下的 dark"""

    light: Color
    dark: Color

    @property
    def accent(self) -> Color:
        """内页小标题色条、序号、圆点和播放键的颜色。取色场较深的一端，掺一些深灰，与盖了磨砂层的封面同一个调子"""
        return blend(self.dark, FROST_SHADE, 0.3)

    @property
    def tint(self) -> Color:
        """引用和转发左侧竖线的浅色"""
        return blend(self.light, WHITE, 0.72)


@dataclass(frozen=True, slots=True)
class Layout:
    """一次分区计算的排版参数。

    渲染器全局只有一个实例，多张卡可能同时在渲染，所以这些参数随调用传递，不放在实例上。
    """

    content_width: int
    tones: Tones
    in_repost: bool
    major_level: int
    """文中最高一级小标题的级别，这一级上方带色条，更低的级别字号略小"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class SectionData:
    """卡片中的一块。高度包含这一块自带的段前留白"""

    height: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class CoverSection(SectionData):
    """首页封面。各行的位置在分区时排好，从封面顶边算起。高度算到内页第一块内容之前"""

    hero: PILImage | None
    """封面图，已缩放到封面图区以内。与卡片同宽时铺满图区，较窄时居中放在色场上"""
    hero_is_video: bool
    """封面图是视频封面，图上压播放键"""
    duration_text: str | None
    time_text: str | None
    title_lines: list[str]
    title_font: FontInfo
    """题名字号随长度递减"""
    avatar: PILImage | None
    """作者头像，没有头像时是人像轮廓。没有作者时为空"""
    author: str
    masthead_top: int
    title_top: int
    author_top: int
    sheet_top: int
    """白色内页顶边的位置"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class TitleSection(SectionData):
    """转发内容的标题"""

    lines: list[str]
    top_gap: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class BylineSection(SectionData):
    """转发内容的署名，作者名后面跟发布时间"""

    avatar: PILImage
    name: str
    time_text: str | None


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class LinesSection(SectionData):
    """按行排的文字块。过长时可以在行之间拆开，分到相邻两页"""

    lines: list[str]
    top_gap: int
    continued: bool = False
    """这一块是上一块拆出来的后半段，段首记号不再画"""
    open_end: bool = False
    """这一块后面还有拆出去的后半段，末行照常两端对齐"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class ParagraphSection(LinesSection):
    """正文段落。以 ●、■、※ 等符号起头时，符号改画成本卡色调的记号，各行与首字对齐"""

    mark: str = ""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class HeadingSection(LinesSection):
    major: bool
    """最高一级小标题上方带色条，下级小标题字号略小"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class QuoteSection(LinesSection):
    """引用里的一段。同一引用的各段竖线相连"""

    joins_previous: bool = False
    joins_next: bool = False


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class ListItemSection(LinesSection):
    marker: str
    """有序列表的序号，无序列表为空串"""
    marker_x: int
    text_x: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class NoteSection(LinesSection):
    """正文末尾的附注"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class DividerSection(SectionData):
    pass


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class FigureSection(SectionData):
    """圆角整图，图注居中"""

    image: PILImage
    caption_lines: list[str] = field(default_factory=list)


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class VideoCoverSection(SectionData):
    """转发内容里的视频封面。卡片自己的视频封面画在首页封面上"""

    cover: PILImage
    duration_text: str | None


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class LinkSection(SectionData):
    """独占一段的链接，绘制为链接卡片"""

    title: str
    url: str
    is_video: bool


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class ImageGridSection(SectionData):
    """多图宫格"""

    images: list[PILImage]
    cols: int
    rows: int
    has_more: bool
    remaining_count: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class RepostSection(SectionData):
    """转发内容缩进后另画成一块，左侧带一道竖线"""

    card: PILImage


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class CommentsLabelSection(SectionData):
    """评论区的栏目名，上方一道分隔线"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class CommentSection(SectionData):
    """一条热门评论。署名行是头像、昵称、发布时间和靠右的点赞数，下面是评论正文"""

    avatar: PILImage
    name: str
    time_text: str | None
    likes_text: str | None
    lines: list[str]


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class ReplySection(SectionData):
    """评论下面的一条楼中楼，退到评论正文的位置，左侧带一道竖线。署名行是昵称、回复时间和靠右的点赞数"""

    name: str
    time_text: str | None
    likes_text: str | None
    lines: list[str]
    joins_previous: bool
    """上面紧接着同一条评论的另一条楼中楼，竖线与它相连"""


@dataclass
class RenderContext:
    """绘制一张画布时的状态"""

    result: ParseResult
    image: PILImage
    draw: ImageDraw.ImageDraw
    left: int
    """内容区左边距"""
    content_width: int
    tones: Tones
    bare: bool = False
    """这一页只有封面，没有内页"""
    y_pos: int = 0
    """当前绘制位置"""


class Renderer:
    """统一的渲染器，将解析结果转换为卡片图片"""

    # 页面
    DEFAULT_CARD_WIDTH = 960
    PADDING = 60
    """页面左右边距，余下的内容宽度正好排 30 个正文汉字"""
    SECTION_SPACING = 6
    """相邻两块之间的最小间距，各块自带的段前留白另算"""
    SHEET_RADIUS = 28
    """白色内页顶边两角的圆角"""
    SHEET_PADDING = 32
    """内页顶边到第一块内容的距离"""
    RUNNING_HEAD_HEIGHT = 64
    """续页顶部窄条露在内页之上的高度"""
    FOOTER_GAP = 48
    """正文末尾到页脚分隔线的距离"""
    FOOTER_ROW_HEIGHT = 64
    """页脚一行的高度，文字在其中上下居中"""
    FOOTER_HEIGHT = FOOTER_GAP + FOOTER_ROW_HEIGHT
    FOOTER_RULE_WIDTH = 2
    """页脚分隔线的粗细"""
    MAX_PAGE_BODY_HEIGHT = 12000 - RUNNING_HEAD_HEIGHT - SHEET_PADDING - FOOTER_HEIGHT
    """单页各块的最大总高度，加上续页窄条和页脚后整页不超过 12000 像素"""

    # 封面
    COVER_TOP = 52
    """没有封面图时平台行上方的留白"""
    HERO_HEIGHT = DEFAULT_CARD_WIDTH * 9 // 16
    """封面图区的高度。图区与卡片同宽，宽高比 16:9"""
    HERO_FILL_RATIO = 1.5
    """宽高比不低于这个值的封面图铺满图区，更方或竖幅的缩小后居中放在色场上"""
    HERO_MIN_SIZE = (400, 200)
    """图文内容里能用作封面图的最小宽高。更小的图放大到图区宽度后会发糊"""
    HERO_INSET_TOP = 28
    HERO_INSET_BOTTOM = 12
    """居中放置的封面图到图区上下缘的留白"""
    HERO_INSET_RADIUS = 12
    HERO_SHADOW_BLUR = 18
    HERO_SHADOW_OFFSET = 10
    HERO_SHADOW_ALPHA = 90
    """居中放置的封面图下方的柔和投影"""
    HERO_FADE_HEIGHT = 190
    """铺满图区的封面图下缘渐隐到色场的高度"""
    HERO_GAP = 24
    """封面图区下缘到平台行的距离"""
    ICON_SIZE = 44
    RUNNING_ICON_SIZE = 32
    """封面和续页窄条上平台标志的高度"""
    ICON_GAP = 14
    WORDMARK_PLATFORMS: ClassVar[frozenset[str]] = frozenset({"acfun", "xhs"})
    """标志本身就是平台名字样的平台，平台行只放标志"""
    MASTHEAD_SIDE_GAP = 32
    """平台名与右侧文字之间至少留出的距离"""
    COVER_TITLE_GAP = 28
    COVER_AUTHOR_GAP = 26
    COVER_LEAD_GAP = 34
    """没有题名时平台行到作者行的距离"""
    COVER_BOTTOM = 40
    """封面最后一行到内页顶边的距离"""
    AVATAR_SIZE = 44
    LEAD_AVATAR_SIZE = 60
    """没有题名的动态把作者放大"""
    REPOST_AVATAR_SIZE = 40
    AVATAR_GAP = 14
    AVATAR_UPSCALE_FACTOR = 2
    """头像圆形裁剪的超采样倍数"""
    BYLINE_TIME_GAP = 16
    PLAY_BADGE_SIZE = 100
    CHIP_MARGIN = 12
    """时长标签到图片边缘的距离"""

    # 正文各块的段前留白
    PARAGRAPH_GAP = 12
    HEADING_GAP = 42
    HEADING_BAR_SIZE = (36, 5)
    HEADING_BAR_GAP = 8
    """一级小标题上方的色条到文字行顶的距离"""
    SUBHEADING_GAP = 22
    QUOTE_GAP = 14
    QUOTE_PARAGRAPH_GAP = 12
    QUOTE_RULE_X = 28
    QUOTE_TEXT_X = 56
    RULE_WIDTH = 3
    """引用和转发左侧竖线的宽度"""
    LIST_MARKER_X = 56
    LIST_NEST_INDENT = 28
    LIST_ITEM_GAP = 2
    LIST_DOT_SIZE = 8
    DIVIDER_HEIGHT = 60
    DIVIDER_DOT_SIZE = 6
    DIVIDER_DOT_STEP = 22
    FIGURE_GAP = 20
    CAPTION_GAP = 12
    LINK_GAP = 12
    VIDEO_COVER_GAP = 12
    GRID_GAP = 12
    REPOST_GAP = 20
    REPOST_INDENT = 28
    REPOST_TITLE_GAP = 14
    NOTE_GAP = 28

    # 评论
    COMMENTS_LABEL = "热门评论"
    COMMENTS_GAP = 44
    """正文末尾到评论区分隔线的距离"""
    COMMENTS_LABEL_GAP = 28
    """评论区分隔线到栏目名的距离"""
    COMMENT_GAP = 28
    """栏目名到第一条评论、相邻两条评论之间的距离"""
    COMMENT_AVATAR_SIZE = 40
    COMMENT_TEXT_GAP = 8
    """评论署名行到正文的距离"""
    COMMENT_MAX_LINES = 6
    REPLY_MAX_LINES = 3
    """评论和楼中楼最多排几行，超出的截掉，末尾接省略号"""
    REPLY_GAP = 12
    """楼中楼上方的留白"""
    REPLY_TEXT_X = 22
    """楼中楼的文字到左侧竖线的距离"""
    LIKE_ICON_SIZE = 22
    LIKE_ICON_GAP = 6

    # 图片与链接卡
    IMAGE_RADIUS = 10
    THUMBNAIL_RADIUS = 8
    PANEL_RADIUS = 14
    IMAGE_EDGE_ALPHA = 20
    """图片边缘暗线的不透明度，满值 255"""
    MAX_COVER_HEIGHT = 800
    LINK_PADDING = 20
    LINK_ICON_SIZE = 44
    IMAGE_GRID_SPACING = 6
    MAX_IMAGES_DISPLAY = 9
    IMAGE_GRID_COLS = 3

    # 颜色
    BG_COLOR: ClassVar[Color] = WHITE
    TEXT_COLOR: ClassVar[Color] = (30, 31, 34)
    EXTRA_COLOR: ClassVar[Color] = (128, 130, 137)
    RULE_COLOR: ClassVar[Color] = (233, 234, 237)
    PANEL_COLOR: ClassVar[Color] = (245, 246, 248)
    """链接卡的浅底"""
    QUOTE_COLOR: ClassVar[Color] = (88, 90, 96)
    COVER_TEXT_COLOR: ClassVar[Color] = WHITE
    COVER_MUTED_ALPHA = 0.85
    """色场上发布时间、页码等次要文字的不透明度"""
    PLAY_BADGE_FILL: ClassVar[ColorAlpha] = (0, 0, 0, 120)

    # 色调
    NEUTRAL_TONE: ClassVar[tuple[Color, Color]] = ((52, 56, 64), (22, 24, 28))
    """石墨色，用于没有专属颜色的平台"""
    PLATFORM_TONES: ClassVar[dict[str, tuple[Color, Color]]] = {
        "acfun": ((246, 76, 96), (220, 50, 74)),
        "allcpp": ((178, 136, 70), (146, 106, 50)),
        "bilibili": ((240, 96, 142), (220, 66, 118)),
        "douyin": ((34, 35, 48), (12, 12, 22)),
        "instagram": ((221, 42, 123), (129, 52, 175)),
        "jmcomic": ((232, 104, 16), (204, 80, 8)),
        "kuaishou": ((250, 78, 16), (226, 52, 4)),
        "metube": ((236, 28, 40), (202, 12, 26)),
        "ncm": ((234, 48, 28), (202, 26, 14)),
        "nga": ((124, 62, 36), (86, 38, 20)),
        "pixiv": ((0, 144, 240), (0, 116, 212)),
        "qzone": ((204, 132, 8), (178, 102, 2)),
        "shipinhao": ((224, 116, 26), (200, 90, 12)),
        "tieba": ((78, 110, 242), (46, 62, 216)),
        "tiktok": ((30, 30, 32), (6, 6, 8)),
        "twitter": ((32, 34, 38), (8, 9, 10)),
        "wechat_mp": ((16, 168, 90), (6, 134, 68)),
        "weibo": ((234, 76, 36), (210, 44, 30)),
        "xhs": ((244, 40, 68), (218, 22, 52)),
        "xiaoheihe": ((52, 56, 64), (22, 24, 28)),
        "youtube": ((236, 28, 40), (202, 12, 26)),
        "zhihu": ((24, 116, 246), (8, 88, 220)),
    }
    """各平台封面色场左上和右下的颜色，取平台主色。主色太浅托不住白字的平台取深一档的同色"""
    FROST_ALPHAS = (0.48, 0.56)
    """磨砂层上端和下端的不透明度"""
    SHEEN_ALPHA = 0.18
    """色场顶端白色反光的不透明度"""
    SHEEN_REACH = 0.5
    """反光从顶端向下淡出的范围，与色场高度之比"""
    SHEEN_SLANT = 0.3
    """反光向右偏斜的程度，越往右淡出得越早"""
    GLOW_ALPHA = 0.28
    """色场右下角高光的不透明度"""
    GLOW_REACH = 0.75
    """右下角高光的半径，与色场边长之比"""

    # 字体
    FONT_SPECS: ClassVar[dict[str, tuple[str, int, float]]] = {
        "platform": ("Bold", 26, 1.3),
        "meta": ("Regular", 21, 1.4),
        "title": ("Bold", 48, 1.34),
        "title_medium": ("Bold", 39, 1.38),
        "title_small": ("Bold", 32, 1.44),
        "author": ("Medium", 24, 1.3),
        "lead": ("Bold", 38, 1.3),
        "running": ("Bold", 22, 1.3),
        "heading": ("Bold", 32, 1.5),
        "subheading": ("Bold", 29, 1.5),
        "byline": ("Medium", 25, 1.3),
        "text": ("Regular", 28, 1.85),
        "quote": ("Regular", 26, 1.8),
        "link": ("Medium", 25, 1.4),
        "extra": ("Regular", 22, 1.6),
        "reply": ("Medium", 22, 1.5),
        "footer": ("Medium", 20, 1.3),
        "indicator": ("Medium", 60, 1.25),
    }
    """字体角色对应 (字重, 字号, 行高倍数)"""
    MARK_FONT_SPEC = ("Regular", 14)
    TITLE_MAX_LINES = (3, 5, 7)
    """封面题名用大、中、小三档字号时各自最多排几行。小字也排不下的长题名改排进正文"""

    # 排版规则
    OPENING_MARKS = "《【「『（〈〔〖‘“([{"
    CLOSING_MARKS = "，。！？；：、）】》〉」』〕〗〙〛…—·”’,.;:!?)]}"
    CLOSING_BRACKETS = "）】》〉」』〕〗〙〛”’)]}"
    LINE_START_BRACKETS = "《【「『（〈〔〖“‘"
    """行首遇到这些全角开括号和开引号时收进半个字宽"""
    LEADER_MARKS = "●○■□▪◆◇♦★☆▶►✦❖•※"
    HEADING_BARS = "▌▍▎"
    LEADER_LINE = re.compile(rf"\n(?=[ \u3000]*[{LEADER_MARKS}{HEADING_BARS}])")
    """段内以符号起头的行另起一段"""
    NUMBERED_HEADING = re.compile(r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})(?:、|．|\.(?!\d))")
    """「1、全新剧情」这类带编号的小节名"""
    SENTENCE_MARKS = "，。！？；：,;!?"
    LEAD_SENTENCE = re.compile(r"[^\n]*?(?:[。！？!?…]+[”’」』）》】]*|\.(?=\s)|$)", re.MULTILINE)
    """正文的第一句，到句末标点或行尾为止"""
    LEAD_TRAILING = "，。；：、,.;:… \u3000"
    """第一句当题名时，接省略号之前去掉的句末标点。问号和叹号带语气，留着"""
    WORD_TAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9:./%@_?&=#~+-]*$")
    WORD_CHAR = re.compile(r"[A-Za-z0-9:./%@_?&=#~+-]")
    WORD_RUN = re.compile(r"[A-Za-z0-9:./%@_?&=#~+-]*")
    """英文单词、数字、日期和网址里的字符，这些连续字符尽量整串换行"""
    URL_BREAK_AFTER = "/@-_?&=#"
    """比一整行还长的网址和邮箱在这些字符之后断行"""
    JUSTIFY_UNITS = re.compile(r"\u3000+|[!-~]+|.")
    """两端对齐时不可拆开的单位，连续的半角字符（英文、数字、网址）算一个"""
    EMOTE_PIECES = re.compile(f"[{EMOTE_FIRST}-{EMOTE_LAST}]|[^{EMOTE_FIRST}-{EMOTE_LAST}]+")
    """把一行拆成单个的平台表情和夹在表情之间的文字"""
    JUSTIFY_MAX_SPACE = 0.33
    """两端对齐时每个半角空格最多加宽的比例（相对字号），多出的宽度先分给空格"""
    JUSTIFY_MAX_GAP = 0.25
    """两端对齐时每个字间最多加宽的比例（相对字号），超过时这一行左对齐"""

    # 资源
    RESOURCES_DIR: ClassVar[Path] = Path(__file__).parent / "resources"
    LOGOS_DIR: ClassVar[Path] = RESOURCES_DIR / "logos"
    LIKE_ICON_PATH: ClassVar[Path] = RESOURCES_DIR / "icons" / "like.png"
    FONT_FILE = str(RESOURCES_DIR / "fonts" / "HarmonyOS_Sans_SC_{}.ttf")
    """鸿蒙字体每个字重一个文件，花括号处填字重名 Regular、Medium 或 Bold"""
    BRAND_NAME = "解析港湾"

    def __init__(self, config: PluginConfig, downloader: Downloader):
        self.cfg = config
        self.downloader = downloader
        self.EMOJI_SOURCE = EmojiCDNSource(
            base_url=self.cfg.emoji_cdn,
            style=self.cfg.emoji_style,
            cache_dir=self.cfg.cache_dir / "emojis",
        )

    # ── 资源 ──

    @classmethod
    def load_resources(cls):
        """加载字体和平台标志"""
        cls._load_fonts()
        cls._load_platform_icons()
        with Image.open(cls.LIKE_ICON_PATH) as icon:
            # 点赞图标只取形状，画的时候再上色
            cls.like_icon: PILImage = cls._scaled_to_height(icon.convert("RGBA"), cls.LIKE_ICON_SIZE).getchannel("A")

    @classmethod
    def _load_font(cls, weight: str, size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.truetype(cls.FONT_FILE.format(weight), size)

    @classmethod
    def _load_fonts(cls):
        infos = {}
        for role, (weight, size, spacing) in cls.FONT_SPECS.items():
            font = cls._load_font(weight, size)
            infos[f"{role}_font"] = FontInfo(font=font, line_height=round(size * spacing), cjk_width=size)
        cls.fontset = FontSet(**infos, mark_font=cls._load_font(*cls.MARK_FONT_SPEC))
        logger.debug("加载卡片字体成功")

    @classmethod
    def _load_platform_icons(cls) -> None:
        """平台标志是透明底的白色图形，宽度不一，按封面和续页窄条两种高度各备一份"""
        cls.cover_icons: dict[str, PILImage] = {}
        cls.running_icons: dict[str, PILImage] = {}
        for path in cls.LOGOS_DIR.rglob("*.png"):
            try:
                with Image.open(path) as img:
                    icon = img.convert("RGBA")
            except Exception:
                continue
            cls.cover_icons[path.stem] = cls._scaled_to_height(icon, cls.ICON_SIZE)
            cls.running_icons[path.stem] = cls._scaled_to_height(icon, cls.RUNNING_ICON_SIZE)

    @staticmethod
    def _scaled_to_height(icon: PILImage, height: int) -> PILImage:
        return icon.resize((round(icon.width * height / icon.height), height), Image.Resampling.LANCZOS)

    @staticmethod
    @lru_cache(maxsize=64)
    def _play_badge(size: int, fill: ColorAlpha, ring: bool) -> PILImage:
        """圆形播放键。封面上用半透明深色底加白色描边，链接卡上用本卡色调的实底"""

        def paint(draw, scale):
            edge = size * scale
            draw.ellipse((0, 0, edge - 1, edge - 1), fill=fill)
            if ring:
                draw.ellipse((0, 0, edge - 1, edge - 1), outline=(255, 255, 255, 235), width=2 * scale)
            triangle = [(edge * 0.40, edge * 0.28), (edge * 0.40, edge * 0.72), (edge * 0.74, edge * 0.50)]
            draw.polygon(triangle, fill=(255, 255, 255, 255))

        return supersampled((size, size), paint)

    @staticmethod
    @lru_cache(maxsize=128)
    def _disc(size: int, color: Color) -> PILImage:
        """实心圆点"""

        def paint(draw, scale):
            draw.ellipse((0, 0, size * scale - 1, size * scale - 1), fill=color)

        return supersampled((size, size), paint)

    @staticmethod
    @lru_cache(maxsize=16)
    def _ring(size: int, color: ColorAlpha, width: float) -> PILImage:
        """头像外圈的圆环"""

        def paint(draw, scale):
            draw.ellipse((0, 0, size * scale - 1, size * scale - 1), outline=color, width=round(width * scale))

        return supersampled((size, size), paint)

    @staticmethod
    @lru_cache(maxsize=8)
    def _avatar_placeholder(size: int, background: ColorAlpha, figure: ColorAlpha) -> PILImage:
        """没有头像时画一个圆形的人像轮廓，按 4 倍尺寸绘制后缩小"""
        edge = size * 4
        placeholder = Image.new("RGBA", (edge, edge), background)
        draw = ImageDraw.Draw(placeholder)
        center, head_radius, head_y = edge / 2, edge / 6, edge * 0.37
        draw.ellipse((center - head_radius, head_y - head_radius, center + head_radius, head_y + head_radius), fill=figure)
        shoulder_half, shoulder_y = edge * 0.3, edge * 0.62
        draw.ellipse((center - shoulder_half, shoulder_y, center + shoulder_half, shoulder_y + edge * 0.6), fill=figure)
        circle = Image.new("L", (edge, edge), 0)
        ImageDraw.Draw(circle).ellipse((0, 0, edge - 1, edge - 1), fill=255)
        placeholder.putalpha(ImageChops.multiply(placeholder.getchannel("A"), circle))
        return placeholder.resize((size, size), Image.Resampling.LANCZOS)

    @staticmethod
    @lru_cache(maxsize=8)
    def _corner_mask(radius: int) -> PILImage:
        """左上角的圆角蒙版，按 4 倍尺寸画四分之一圆后缩小"""
        edge = radius * 4
        corner = Image.new("L", (edge, edge), 0)
        ImageDraw.Draw(corner).ellipse((0, 0, 2 * edge - 1, 2 * edge - 1), fill=255)
        return corner.resize((radius, radius), Image.Resampling.LANCZOS)

    @classmethod
    def _rounded_mask(cls, size: tuple[int, int], radius: int) -> PILImage:
        """圆角矩形蒙版。只在四角贴上平滑的圆角，大图不必整张超采样"""
        width, height = size
        mask = Image.new("L", size, 255)
        radius = min(radius, width // 2, height // 2)
        if radius < 1:
            return mask
        corner = cls._corner_mask(radius)
        mask.paste(corner, (0, 0))
        mask.paste(corner.transpose(Image.Transpose.FLIP_LEFT_RIGHT), (width - radius, 0))
        mask.paste(corner.transpose(Image.Transpose.FLIP_TOP_BOTTOM), (0, height - radius))
        mask.paste(corner.transpose(Image.Transpose.ROTATE_180), (width - radius, height - radius))
        return mask

    @staticmethod
    @lru_cache(maxsize=1)
    def _fade_ramp() -> PILImage:
        """自上而下由不透明渐变到透明的蒙版，两端变化平缓"""

        def ease(value: int) -> int:
            progress = value / 255
            return round(255 * (1 - progress * progress * (3 - 2 * progress)))

        return Image.linear_gradient("L").point(ease)

    def _fade_mask(self, size: tuple[int, int], fade_height: int) -> PILImage:
        """整图不透明，只在下缘 fade_height 的高度内渐隐"""
        mask = Image.new("L", size, 255)
        ramp = self._fade_ramp().resize((size[0], fade_height), Image.Resampling.BICUBIC)
        mask.paste(ramp, (0, size[1] - fade_height))
        return mask

    def _soft_shadow(self, size: tuple[int, int], radius: int) -> PILImage:
        """圆角矩形的柔和投影蒙版，四周各多出两倍模糊半径"""
        margin = 2 * self.HERO_SHADOW_BLUR
        mask = Image.new("L", (size[0] + 2 * margin, size[1] + 2 * margin), 0)
        mask.paste(self.HERO_SHADOW_ALPHA, (margin, margin), self._rounded_mask(size, radius))
        return mask.filter(ImageFilter.GaussianBlur(self.HERO_SHADOW_BLUR))

    # ── 色调 ──

    @classmethod
    @lru_cache(maxsize=64)
    def _field_swatch(cls, tones: Tones) -> PILImage:
        """色场的小样，用时放大到所需尺寸。

        底色是平台主色左上亮右下暗的对角渐变。其上盖一层灰色的磨砂层，上端浅下端深，把颜色压得柔和。
        最上面是两处白色的光，一道反光顶端最亮，向下淡出，一团高光落在右下角，向四周淡出。
        """
        edge = 64
        steps = 2 * edge - 2
        alpha_top, alpha_bottom = cls.FROST_ALPHAS
        glow_radius = edge * cls.GLOW_REACH
        pixels = []
        for y in range(edge):
            depth = y / (edge - 1)
            frost = blend(FROST_TINT, FROST_SHADE, depth)
            frost_alpha = alpha_top + (alpha_bottom - alpha_top) * depth
            for x in range(edge):
                color = blend(blend(tones.light, tones.dark, (x + y) / steps), frost, frost_alpha)
                sheen = max(0.0, 1 - (y + cls.SHEEN_SLANT * x) / (edge * cls.SHEEN_REACH))
                color = blend(color, WHITE, cls.SHEEN_ALPHA * sheen * sheen)
                glow = max(0.0, 1 - math.hypot(edge - 1 - x, edge - 1 - y) / glow_radius)
                pixels.append(blend(color, WHITE, cls.GLOW_ALPHA * glow * glow))
        swatch = Image.new("RGB", (edge, edge))
        swatch.putdata(pixels)
        return swatch

    def _field(self, size: tuple[int, int], tones: Tones) -> PILImage:
        return self._field_swatch(tones).resize(size, Image.Resampling.BICUBIC)

    # ── 对外接口 ──

    async def render_card(self, result: ParseResult, *, max_bytes: int | None = None) -> list[Path]:
        """渲染有序卡片页，并对每个编码文件执行真实字节验收。平台表情先下载好，排版和绘制时取用"""
        token = CARD_EMOTES.set(await self._load_emotes(result))
        try:
            return await self._render_pages(result, max_bytes or self.cfg.rendered_image_max_bytes)
        finally:
            CARD_EMOTES.reset(token)

    async def _render_pages(self, result: ParseResult, max_bytes: int) -> list[Path]:
        hero = await self._cover_image(result)
        tones = Tones(*self.PLATFORM_TONES.get(result.platform.name, self.NEUTRAL_TONE))
        groups = await self._card_groups(result, hero, tones)
        while groups:
            pages: list[Path] = []
            completed = False
            try:
                for index, group in enumerate(groups):
                    page = await self._page_image(result, group, tones, index=index, count=len(groups))
                    try:
                        pages.append(await self._encode_page_under_limit(page, max_bytes=max_bytes))
                    except ValueError:
                        split = self._split_page_group(group)
                        if split is None or len(groups) >= 1000:
                            raise
                        groups[index : index + 1] = list(split)
                        break
                    finally:
                        page.close()
                else:
                    completed = True
                    return pages
            finally:
                if not completed:
                    for path in pages:
                        path.unlink(missing_ok=True)
        raise ValueError("没有可渲染内容")

    async def _load_emotes(self, result: ParseResult) -> CardEmotes:
        """下载正文、转发内容和热门评论里的平台表情。同一张图只下载一次，下载失败的表情保留文字"""
        urls = dict(result.emotes)
        if result.repost:
            urls.update(result.repost.emotes)
        for comment in result.comments:
            for item in (comment, *comment.replies):
                urls.update(item.emotes)
        unique_urls = list(dict.fromkeys(urls.values()))
        paths = await asyncio.gather(
            *(self.downloader.download_img(url, proxy=None) for url in unique_urls), return_exceptions=True
        )
        char_of_url: dict[str, str] = {}
        images: dict[str, PILImage] = {}
        for index, (url, path) in enumerate(zip(unique_urls, paths)):
            image = self._load_emote(path) if isinstance(path, Path) else None
            if image is not None:
                char_of_url[url] = chr(ord(EMOTE_FIRST) + index)
                images[char_of_url[url]] = image
        chars = {code: char_of_url[url] for code, url in urls.items() if url in char_of_url}
        if not chars:
            return CardEmotes()
        pattern = re.compile("|".join(re.escape(code) for code in sorted(chars, key=len, reverse=True)))
        return CardEmotes(chars=chars, images=images, pattern=pattern)

    @suppress_exception
    def _load_emote(self, path: Path) -> PILImage | None:
        """表情图裁掉四周的透明边，各平台的表情画出来大小一致"""
        with Image.open(path) as source:
            image = source.convert("RGBA")
        box = image.getbbox()
        return image.crop(box) if box else None

    @staticmethod
    def _emote_text(text: str) -> str:
        """把这张卡片里有图的平台表情换成对应的私用区字符"""
        emotes = CARD_EMOTES.get()
        if emotes.pattern is None:
            return text
        return emotes.pattern.sub(lambda match: emotes.chars[match.group()], text)

    def card_images(self, result: ParseResult) -> list[MediaContent]:
        """卡片里完整画出的图片，顺序与卡片一致。

        包括文章正文图片、单张配图和图文内容的图片，以及转发内容里的这几类图片。
        宫格里的方形缩略图和视频封面不算，它们没有完整显示原图。
        """
        if result.document is not None:
            images: list[MediaContent] = [
                block.source for block in iter_delivery_blocks(result.document.blocks) if isinstance(block, ImageBlock)
            ]
        elif result.video_contents:
            images = []
        elif len(result.img_contents) == 1:
            images = list(result.img_contents)
        elif result.img_contents:
            images = []
        else:
            images = list(result.graphics_contents)
        if result.repost:
            images.extend(self.card_images(result.repost))
        return images

    # ── 分页 ──

    async def _card_groups(self, result: ParseResult, hero: PILImage | None, tones: Tones) -> list[list[SectionData]]:
        """在分配画布前按块分页。

        放不下的块整块移到下一页。比一整页还高的文字块先填满当前页剩余的位置，余下的行接到下一页。
        分好后再调整页尾，小标题随下文换页，附注不单独成页。
        """
        limit = self.MAX_PAGE_BODY_HEIGHT
        content_width = self.DEFAULT_CARD_WIDTH - 2 * self.PADDING
        sections = await self._calculate_sections(result, content_width, tones, hero=hero)
        groups: list[list[SectionData]] = []
        current: list[SectionData] = []
        height = 0
        for section in sections:
            section = self._fit_page(section, limit)
            while True:
                spacing = self.SECTION_SPACING if current else 0
                room = limit - height - spacing
                if section.height <= room:
                    current.append(section)
                    height += spacing + section.height
                    break
                head_lines = self._lines_fitting(section, room) if section.height > limit else 0
                if head_lines:
                    head, section = self._split_lines(section, head_lines)
                    current.append(head)
                elif not current:
                    raise ValueError("单个图片或布局块超过卡片页最大像素高度")
                groups.append(current)
                current = []
                height = 0
        if current:
            groups.append(current)

        for page, following in zip(groups, groups[1:]):
            lonely_note = len(following) == 1 and isinstance(following[0], NoteSection)
            while len(page) > 1 and (lonely_note or isinstance(page[-1], (HeadingSection, CommentsLabelSection))):
                if self._stack_height([page[-1], *following]) > limit:
                    break
                following.insert(0, page.pop())
                lonely_note = False
        return groups

    def _fit_page(self, section: SectionData, limit: int) -> SectionData:
        """图片和转发小卡超过单页高度时等比缩小"""
        if section.height <= limit or not isinstance(section, (FigureSection, RepostSection)):
            return section
        image = section.image if isinstance(section, FigureSection) else section.card
        other_height = section.height - image.height
        available = limit - other_height
        if available <= 0:
            return section
        ratio = available / image.height
        resized = image.resize((max(1, int(image.width * ratio)), max(1, int(image.height * ratio))), Image.Resampling.LANCZOS)
        if isinstance(section, FigureSection):
            return replace(section, image=resized, height=other_height + resized.height)
        return replace(section, card=resized, height=other_height + resized.height)

    def _lines_font(self, section: LinesSection) -> FontInfo:
        match section:
            case HeadingSection():
                return self.fontset.heading_font if section.major else self.fontset.subheading_font
            case QuoteSection():
                return self.fontset.quote_font
            case NoteSection():
                return self.fontset.extra_font
            case _:
                return self.fontset.text_font

    def _lines_fitting(self, section: SectionData, room: int) -> int:
        """文字块在 room 高度内能放下的行数，前后两段都至少留两行，放不下时返回 0"""
        if not isinstance(section, LinesSection):
            return 0
        count = min((room - section.top_gap) // self._lines_font(section).line_height, len(section.lines) - 2)
        return count if count >= 2 else 0

    def _split_lines(self, section: LinesSection, count: int) -> tuple[LinesSection, LinesSection]:
        """在第 count 行之后拆开，前半段保留段前留白，后半段从新页顶部接着排"""
        line_height = self._lines_font(section).line_height
        head_lines, tail_lines = section.lines[:count], section.lines[count:]
        head = replace(section, lines=head_lines, open_end=True, height=section.top_gap + len(head_lines) * line_height)
        tail = replace(section, lines=tail_lines, continued=True, top_gap=0, height=len(tail_lines) * line_height)
        if isinstance(section, QuoteSection):
            head = replace(head, joins_next=True)
            tail = replace(tail, joins_previous=True)
        return head, tail

    def _split_page_group(self, group: list[SectionData]) -> tuple[list[SectionData], list[SectionData]] | None:
        """单页编码后仍超过字节上限时，把这一页拆成两页"""
        if len(group) > 1:
            middle = len(group) // 2
            return group[:middle], group[middle:]
        section = group[0]
        if isinstance(section, LinesSection) and len(section.lines) > 1:
            head, tail = self._split_lines(section, len(section.lines) // 2)
            return [head], [tail]
        return None

    def _stack_height(self, sections: list[SectionData]) -> int:
        return sum(section.height for section in sections) + self.SECTION_SPACING * max(0, len(sections) - 1)

    # ── 分区计算 ──

    async def _calculate_sections(
        self,
        result: ParseResult,
        content_width: int,
        tones: Tones,
        *,
        hero: PILImage | None = None,
        in_repost: bool = False,
    ) -> list[SectionData]:
        document = result.document
        layout = Layout(
            content_width=content_width,
            tones=tones,
            in_repost=in_repost,
            major_level=min(self._heading_levels(document.blocks), default=1) if document is not None else 1,
        )
        sections: list[SectionData] = []
        text_in_title = False
        if in_repost:
            # 转发里先署名后标题，与社交平台的转发样式一致
            if result.author is not None:
                sections.append(await self._byline_section(result))
            if result.title:
                font = self.fontset.heading_font
                lines = self._title_lines(result.title, content_width, font)
                gap = self.REPOST_TITLE_GAP
                sections.append(TitleSection(height=gap + len(lines) * font.line_height, lines=lines, top_gap=gap))
        else:
            title = result.title or ""
            if not title:
                title, text_in_title = self._lead_title(self._lead_text(result), content_width)
            cover = await self._cover_section(result, title, hero, content_width)
            sections.append(cover)
            if result.title and not cover.title_lines:
                # 题名长得上不了封面，排在正文最前面
                sections.extend(self._paragraph_sections(result.title, layout))

        if document is not None:
            for block in document.blocks:
                if text_in_title and self._is_plain_paragraph(block):
                    continue
                sections.extend(await self._block_sections(block, layout))
        else:
            media = await self._media_sections(result, layout, hero)
            body = [] if text_in_title else self._paragraph_sections(self._body_text(result), layout)
            # 视频先封面后简介，图片动态先正文后配图，图文混排保持原顺序
            media_first = not result.img_contents or any(isinstance(section, VideoCoverSection) for section in media)
            sections.extend([*media, *body] if media_first else [*body, *media])

        if result.repost:
            repost = await self._repost_section(result.repost, layout)
            if repost is not None:
                sections.append(repost)

        if result.extra_info:
            font = self.fontset.extra_font
            notes = self._wrap_text(result.extra_info, content_width, font)
            gap = self.NOTE_GAP
            sections.append(NoteSection(height=gap + len(notes) * font.line_height, lines=notes, top_gap=gap))
        if not in_repost:
            sections.extend(await self._comment_sections(result.comments, content_width))
        return sections

    async def _comment_sections(self, comments: list[HotComment], content_width: int) -> list[SectionData]:
        """卡片末尾的热门评论。栏目名之后每条评论一块，楼中楼各自一块，跟在所属的评论后面"""
        if not comments:
            return []
        fonts = self.fontset
        text_font = fonts.quote_font
        text_width = content_width - self.COMMENT_AVATAR_SIZE - self.AVATAR_GAP
        label_height = self.COMMENTS_GAP + self.FOOTER_RULE_WIDTH + self.COMMENTS_LABEL_GAP + fonts.link_font.line_height
        sections: list[SectionData] = [CommentsLabelSection(height=label_height)]
        avatars = await asyncio.gather(*(self._comment_avatar(comment.author) for comment in comments))
        for comment, avatar in zip(comments, avatars):
            lines = self._clamped_lines(comment.text, text_width, text_font, self.COMMENT_MAX_LINES)
            sections.append(
                CommentSection(
                    height=self.COMMENT_GAP + avatar.height + self.COMMENT_TEXT_GAP + len(lines) * text_font.line_height,
                    avatar=avatar,
                    name=comment.author.name,
                    time_text=self._time_text(comment.timestamp),
                    likes_text=self._count_text(comment.likes),
                    lines=lines,
                )
            )
            for index, reply in enumerate(comment.replies):
                lines = self._clamped_lines(reply.text, text_width - self.REPLY_TEXT_X, text_font, self.REPLY_MAX_LINES)
                sections.append(
                    ReplySection(
                        height=self.REPLY_GAP + fonts.reply_font.line_height + len(lines) * text_font.line_height,
                        name=reply.author.name,
                        time_text=self._time_text(reply.timestamp),
                        likes_text=self._count_text(reply.likes),
                        lines=lines,
                        joins_previous=index > 0,
                    )
                )
        return sections

    async def _comment_avatar(self, author: Author) -> PILImage:
        """评论者的头像，下载不到时用人像轮廓顶替"""
        size = self.COMMENT_AVATAR_SIZE
        try:
            path = await author.get_avatar_path()
        except Exception:
            path = None
        placeholder = self._avatar_placeholder(size, (*self.RULE_COLOR, 255), (*self.PANEL_COLOR, 255))
        return self._load_and_process_avatar(path, size) or placeholder

    def _clamped_lines(self, text: str, width: int, font: FontInfo, max_lines: int) -> list[str]:
        """评论按宽度分行，空行并掉。超过 max_lines 行时截断，末行接省略号"""
        lines = self._wrap_text(re.sub(r"\s*\n\s*", "\n", text.strip()), width, font) or [""]
        if len(lines) <= max_lines:
            return lines
        last = lines[max_lines - 1]
        while last and font.get_text_width(last + "…") > width:
            last = last[:-1]
        return [*lines[: max_lines - 1], last + "…"]

    @staticmethod
    def _count_text(count: int | None) -> str | None:
        """点赞数，满一万时写成几点几万。平台没给或还没人点赞时不显示"""
        if not count:
            return None
        return str(count) if count < 10000 else f"{count / 10000:.1f}万"

    def _is_plain_paragraph(self, block) -> bool:
        """文章里普通的文字段落。独占一段的链接画成链接卡，不算在内"""
        return isinstance(block, ParagraphBlock) and self._single_link(block) is None

    def _lead_text(self, result: ParseResult) -> str:
        """没有题名时用来取第一句的正文，文章取各个文字段落"""
        if result.document is None:
            return self._body_text(result)
        return "\n".join(block_text(block) for block in result.document.blocks if self._is_plain_paragraph(block))

    def _lead_title(self, text: str, content_width: int) -> tuple[str, bool]:
        """没有题名的动态取正文第一句当题名，返回题名和正文是否已经全部写进题名。

        第一句太长时截到大字号题名排得下的长度。后面还有正文时去掉句末标点，接上省略号。
        正文只有这一句时原样当题名，正文不再重复排一遍。
        """
        text = self._emote_text(text.strip())
        if not text:
            return "", False
        font, max_lines = self.fontset.title_font, self.TITLE_MAX_LINES[0]
        excerpt = self.LEAD_SENTENCE.match(text).group().strip()
        lines = self._wrap_text(excerpt, content_width, font)
        if len(lines) > max_lines:
            excerpt = excerpt[: sum(len(line) for line in lines[:max_lines])]
        while len(self._wrap_text(excerpt + "…", content_width, font)) > max_lines:
            excerpt = excerpt[:-1]
        if excerpt == text:
            return text, True
        excerpt = excerpt.rstrip(self.LEAD_TRAILING)
        return (excerpt + "…" if excerpt else ""), False

    async def _cover_section(self, result: ParseResult, title: str, hero: PILImage | None, content_width: int) -> CoverSection:
        """排出封面上各行的位置。题名和正文都没有的动态把作者放大，顶替题名的位置"""
        title_font, title_lines = self._cover_title(title, content_width)
        avatar = None
        if result.author is not None:
            size = self.AVATAR_SIZE if title_lines else self.LEAD_AVATAR_SIZE
            avatar = self._load_and_process_avatar(await result.author.get_avatar_path(), size)
            avatar = avatar or self._avatar_placeholder(size, (255, 255, 255, 56), (255, 255, 255, 150))

        masthead_top = self.COVER_TOP if hero is None else self.HERO_HEIGHT + self.HERO_GAP
        bottom = masthead_top + self.ICON_SIZE
        title_top = bottom + self.COVER_TITLE_GAP
        if title_lines:
            bottom = title_top + len(title_lines) * title_font.line_height
        author_top = bottom + (self.COVER_AUTHOR_GAP if title_lines else self.COVER_LEAD_GAP)
        if avatar is not None:
            bottom = author_top + avatar.height
        sheet_top = bottom + self.COVER_BOTTOM
        video_cover = hero is not None and self._has_video_cover(result)
        return CoverSection(
            height=sheet_top + self.SHEET_PADDING,
            hero=hero,
            hero_is_video=video_cover,
            duration_text=self._duration_text(result.video_contents[0].duration) if video_cover else None,
            time_text=self._time_text(result.timestamp),
            title_lines=title_lines,
            title_font=title_font,
            avatar=avatar,
            author=result.author.name if result.author is not None else "",
            masthead_top=masthead_top,
            title_top=title_top,
            author_top=author_top,
            sheet_top=sheet_top,
        )

    def _cover_title(self, title: str, content_width: int) -> tuple[FontInfo, list[str]]:
        """封面题名的字号和分行。字号随长度递减，最小一档也超出行数时题名不上封面，分行为空"""
        fonts = self.fontset
        title_fonts = (fonts.title_font, fonts.title_medium_font, fonts.title_small_font)
        for font, max_lines in zip(title_fonts, self.TITLE_MAX_LINES):
            lines = self._title_lines(title, content_width, font)
            if len(lines) <= max_lines:
                return font, lines
        return fonts.title_font, []

    def _time_text(self, timestamp: int | None) -> str | None:
        if timestamp is None:
            return None
        moment = datetime.fromtimestamp(timestamp, self.cfg.timezone)
        return f"{moment.year}年{moment.month}月{moment.day}日 {moment:%H:%M}"

    @staticmethod
    def _duration_text(seconds: float) -> str | None:
        if not seconds:
            return None
        minutes, second = divmod(int(seconds), 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{second:02d}" if hours else f"{minutes}:{second:02d}"

    @staticmethod
    def _ellipsize(text: str, width: float, font: FontInfo) -> str:
        if font.get_text_width(text) <= width:
            return text
        while text and font.get_text_width(text + "…") > width:
            text = text[:-1]
        return text + "…"

    @staticmethod
    def _measure(text: str, font: FontInfo) -> float:
        """整串量出的宽度，比逐字取整相加更准，用于右对齐。表情和平台表情按各自的宽度计算，含表情时仍逐字相加"""
        has_emote = any(is_emote(char) for char in text)
        return font.get_text_width(text) if has_emote or contains_emoji([text]) else font.font.getlength(text)

    async def _byline_section(self, result: ParseResult) -> BylineSection:
        size = self.REPOST_AVATAR_SIZE
        avatar = self._load_and_process_avatar(await result.author.get_avatar_path(), size)
        return BylineSection(
            height=size,
            avatar=avatar or self._avatar_placeholder(size, (*self.RULE_COLOR, 255), (*self.PANEL_COLOR, 255)),
            name=result.author.name,
            time_text=self._time_text(result.timestamp),
        )

    def _heading_levels(self, blocks):
        for block in blocks:
            if isinstance(block, HeadingBlock):
                yield block.level
            elif isinstance(block, QuoteBlock):
                yield from self._heading_levels(block.blocks)
            elif isinstance(block, ListBlock):
                for item in block.items:
                    yield from self._heading_levels(item)

    @staticmethod
    def _single_link(block) -> LinkInline | None:
        """整段只有一个链接时返回这个链接"""
        if (
            isinstance(block, ParagraphBlock)
            and len(block.inlines) == 1
            and isinstance(block.inlines[0], LinkInline)
            and block.inlines[0].safe_url
        ):
            return block.inlines[0]
        return None

    async def _block_sections(self, block, layout: Layout) -> list[SectionData]:
        if isinstance(block, ImageBlock):
            figure = await self._figure_section(block.source, block.caption or block.alt, layout.content_width)
            if figure is None:
                raise ValueError("正文图片无法渲染，已中止完整卡片输出")
            return [figure]
        if isinstance(block, HeadingBlock):
            return self._heading_sections(block_text(block).strip(), block.level, layout)
        if isinstance(block, QuoteBlock):
            return await self._quote_sections(block, layout)
        if isinstance(block, ListBlock):
            return await self._list_sections(block, layout, depth=0)
        if isinstance(block, DividerBlock):
            return [DividerSection(height=self.DIVIDER_HEIGHT)]
        if isinstance(block, UnsupportedBlock) and block.source_url:
            return [self._link_section(block.label, block.source_url, layout.content_width)]
        link = self._single_link(block)
        if link is not None:
            return [self._link_section(link.display_text, link.safe_url, layout.content_width)]
        return self._paragraph_sections(block_text(block).strip(), layout)

    def _paragraph_sections(self, text: str | None, layout: Layout) -> list[SectionData]:
        """按空行分段。段内以符号起头的行另起一段，▌ 起头的短行和带编号的短行升为小标题"""
        font = self.fontset.text_font
        width = layout.content_width
        sections: list[SectionData] = []
        for part in re.split(r"\n\s*\n", text or ""):
            for index, chunk in enumerate(self.LEADER_LINE.split(part.strip())):
                chunk = chunk.strip()
                first_line, _, rest = chunk.partition("\n")
                heading = self._bar_heading(first_line, width)
                if heading:
                    sections.extend(self._heading_sections(heading, layout.major_level, layout))
                    chunk = rest.strip()
                if not chunk:
                    continue
                top_gap = self.PARAGRAPH_GAP if index == 0 else self.LIST_ITEM_GAP
                if chunk[0] in self.LEADER_MARKS:
                    lines = self._wrap_text(chunk[1:].lstrip(), width - font.cjk_width, font) or [""]
                    height = top_gap + len(lines) * font.line_height
                    sections.append(ParagraphSection(height=height, lines=lines, top_gap=top_gap, mark=chunk[0]))
                elif self._is_numbered_heading(chunk, width):
                    sections.extend(self._heading_sections(chunk, layout.major_level + 1, layout))
                else:
                    lines = self._wrap_text(chunk, width, font)
                    height = top_gap + len(lines) * font.line_height
                    sections.append(ParagraphSection(height=height, lines=lines, top_gap=top_gap))
        return sections

    def _bar_heading(self, line: str, content_width: int) -> str | None:
        """▌ 起头且一行写得下的行视为小标题，返回去掉竖条后的标题文字"""
        if not line or line[0] not in self.HEADING_BARS:
            return None
        heading = line[1:].strip()
        if not heading or len(self._wrap_text(heading, content_width, self.fontset.heading_font)) > 1:
            return None
        return heading

    def _is_numbered_heading(self, chunk: str, content_width: int) -> bool:
        """「1、全新剧情」这类编号起头、不成句且一行写得下的短段视为下级小标题"""
        return (
            "\n" not in chunk
            and self.NUMBERED_HEADING.match(chunk) is not None
            and not any(mark in chunk for mark in self.SENTENCE_MARKS)
            and len(self._wrap_text(chunk, content_width, self.fontset.subheading_font)) == 1
        )

    def _heading_sections(self, text: str, level: int, layout: Layout) -> list[SectionData]:
        if not text:
            return []
        major = level <= layout.major_level
        font = self.fontset.heading_font if major else self.fontset.subheading_font
        lines = self._wrap_text(text, layout.content_width, font)
        gap = self.HEADING_GAP if major else self.SUBHEADING_GAP
        return [HeadingSection(height=gap + len(lines) * font.line_height, lines=lines, top_gap=gap, major=major)]

    async def _quote_sections(self, block: QuoteBlock, layout: Layout) -> list[SectionData]:
        """引用里的文字每段一块，竖线相连。图片和列表等照常排在引用之后"""
        font = self.fontset.quote_font
        width = layout.content_width - self.QUOTE_TEXT_X
        sections: list[SectionData] = []
        quote: list[QuoteSection] = []
        for child in [*block.blocks, None]:
            if isinstance(child, (ParagraphBlock, HeadingBlock)) and self._single_link(child) is None:
                for part in re.split(r"\n\s*\n", block_text(child).strip()):
                    lines = self._wrap_text(part.strip(), width, font)
                    if not lines:
                        continue
                    # 段间距扣掉块间距，同一引用里的段落间隔为 QUOTE_PARAGRAPH_GAP
                    gap = self.QUOTE_PARAGRAPH_GAP - self.SECTION_SPACING if quote else self.QUOTE_GAP
                    if quote:
                        quote[-1] = replace(quote[-1], joins_next=True)
                    quote.append(
                        QuoteSection(
                            height=gap + len(lines) * font.line_height,
                            lines=lines,
                            top_gap=gap,
                            joins_previous=bool(quote),
                        )
                    )
                continue
            sections.extend(quote)
            quote = []
            if child is not None:
                sections.extend(await self._block_sections(child, layout))
        return sections

    async def _list_sections(self, block: ListBlock, layout: Layout, depth: int) -> list[SectionData]:
        """序号或圆点退进两格，条目换行后与条目首字对齐"""
        font = self.fontset.text_font
        markers = [f"{index}." if block.ordered else "" for index in range(1, len(block.items) + 1)]
        marker_x = self.LIST_MARKER_X + depth * self.LIST_NEST_INDENT
        marker_width = max(font.get_text_width(marker) for marker in markers) + 10 if block.ordered else 22
        text_x = marker_x + marker_width
        sections: list[SectionData] = []
        for index, item in enumerate(block.items):
            text, rest = "", item
            if item and isinstance(item[0], ParagraphBlock) and self._single_link(item[0]) is None:
                text, rest = block_text(item[0]).strip(), item[1:]
            lines = self._wrap_text(text, layout.content_width - text_x, font) or [""]
            gap = self.PARAGRAPH_GAP if index == 0 else self.LIST_ITEM_GAP
            sections.append(
                ListItemSection(
                    height=gap + len(lines) * font.line_height,
                    lines=lines,
                    top_gap=gap,
                    marker=markers[index],
                    marker_x=marker_x,
                    text_x=text_x,
                )
            )
            for child in rest:
                if isinstance(child, ListBlock):
                    sections.extend(await self._list_sections(child, layout, depth + 1))
                else:
                    sections.extend(await self._block_sections(child, layout))
        return sections

    def _link_section(self, title: str, url: str, content_width: int) -> LinkSection:
        """链接卡片固定两行，标题和网址超长时截断"""
        is_video = "/video/" in url or "youtube.com/watch" in url or "youtu.be/" in url
        text_width = content_width - 2 * self.LINK_PADDING
        if is_video:
            text_width -= self.LINK_ICON_SIZE + self.LINK_PADDING
        title_font, url_font = self.fontset.link_font, self.fontset.extra_font
        height = self.LINK_GAP + 2 * self.LINK_PADDING + title_font.line_height + url_font.line_height
        return LinkSection(
            height=height,
            title=self._ellipsize(title, text_width, title_font),
            url=self._ellipsize(url, text_width, url_font),
            is_video=is_video,
        )

    async def _figure_section(self, content: MediaContent, caption: str | None, content_width: int) -> FigureSection | None:
        image = await self._load_figure_image(content, content_width)
        if image is None:
            return None
        font = self.fontset.extra_font
        caption_lines = self._wrap_text(caption, content_width, font) if caption else []
        height = self.FIGURE_GAP + image.height + self.FIGURE_GAP // 2
        if caption_lines:
            height += self.CAPTION_GAP + len(caption_lines) * font.line_height
        return FigureSection(height=height, image=image, caption_lines=caption_lines)

    @suppress_exception_async
    async def _load_figure_image(self, content: MediaContent, max_width: int) -> PILImage | None:
        """整图按内容宽度缩放，不限高度。另建下载对象等待路径，不改动原内容的下载任务"""
        path = await GraphicsContent(content.path_task).get_path()
        with Image.open(path) as original:
            image = original.convert("RGBA")
        if image.width > max_width:
            size = (max_width, max(1, round(image.height * max_width / image.width)))
            image = image.resize(size, Image.Resampling.LANCZOS)
        return image

    async def _media_sections(self, result: ParseResult, layout: Layout, hero: PILImage | None) -> list[SectionData]:
        """视频封面已经画在卡片封面上时不再排媒体。转发里的视频画封面，单图画整图，多图画宫格，图文内容逐段排。

        封面图取自第一张配图时，配图照常排在正文里。
        """
        if hero is not None and self._has_video_cover(result):
            return []
        width = layout.content_width
        if layout.in_repost:
            cover = self._load_and_resize_cover(await result.cover_path, width)
            if cover is not None:
                duration = self._duration_text(result.video_contents[0].duration)
                return [VideoCoverSection(height=self.VIDEO_COVER_GAP + cover.height, cover=cover, duration_text=duration)]
        images = result.img_contents
        if len(images) == 1:
            figure = await self._figure_section(images[0], None, width)
            return [figure] if figure else []
        if images:
            grid = await self._calculate_image_grid_section(result, width)
            return [grid] if grid else []
        sections: list[SectionData] = []
        for graphics in result.graphics_contents:
            sections.extend(self._paragraph_sections(graphics.text, layout))
            figure = await self._figure_section(graphics, graphics.alt, width)
            if figure:
                sections.append(figure)
        return sections

    @staticmethod
    def _body_text(result: ParseResult) -> str:
        parts = [result.text] if result.text else []
        seen: set[int] = set()
        candidates = list(result.contents)
        for group in result.send_groups:
            candidates.extend(group.contents)
        for content in candidates:
            if isinstance(content, TextContent) and id(content) not in seen:
                seen.add(id(content))
                if content.text and content.text != result.text:
                    parts.append(content.text)
        return "\n\n".join(parts)

    async def _repost_section(self, repost: ParseResult, layout: Layout) -> RepostSection | None:
        """转发内容缩进后另画一块，左侧一道竖线，字号与正文相同。转发内容为空时返回 None"""
        indent = self.REPOST_INDENT
        content_width = layout.content_width - indent
        sections = await self._calculate_sections(repost, content_width, layout.tones, in_repost=True)
        if not sections:
            return None
        image = Image.new("RGB", (layout.content_width, self._stack_height(sections)), self.BG_COLOR)
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, self.RULE_WIDTH - 1, image.height - 1), fill=layout.tones.tint)
        ctx = RenderContext(result=repost, image=image, draw=draw, left=indent, content_width=content_width, tones=layout.tones)
        await self._draw_sections(ctx, sections)
        return RepostSection(height=self.REPOST_GAP + image.height, card=image)

    @staticmethod
    def _has_video_cover(result: ParseResult) -> bool:
        """卡片封面放视频封面。文章按正文结构排版，正文里嵌的视频不上封面"""
        return result.document is None and bool(result.video_contents)

    async def _cover_image(self, result: ParseResult) -> PILImage | None:
        """卡片封面图。视频取视频封面，图文内容取第一张够大的图，等比放大到铺满图区"""
        if self._has_video_cover(result):
            return self._load_hero(await result.cover_path)
        if result.document is not None:
            images = [block.source for block in iter_delivery_blocks(result.document.blocks) if isinstance(block, ImageBlock)]
        else:
            images = [*result.img_contents, *result.graphics_contents]
        for content in images:
            hero = await self._image_hero(content)
            if hero is not None:
                return hero
        return None

    @suppress_exception_async
    async def _image_hero(self, content: MediaContent) -> PILImage | None:
        """配图等比缩放到铺满封面图区，横图居中裁切，竖图从顶部裁切，长截图留下开头。分隔线、小图标这类小图放大后发糊，不用作封面"""
        path = await GraphicsContent(content.path_task).get_path()
        with Image.open(path) as original:
            image = original.convert("RGB")
        if image.width < self.HERO_MIN_SIZE[0] or image.height < self.HERO_MIN_SIZE[1]:
            return None
        centering = (0.5, 0.0) if image.height > image.width else (0.5, 0.5)
        return ImageOps.fit(image, (self.DEFAULT_CARD_WIDTH, self.HERO_HEIGHT), Image.Resampling.LANCZOS, centering=centering)

    @suppress_exception
    def _load_hero(self, cover_path: Path | None) -> PILImage | None:
        """卡片封面用的视频封面图，统一放进与卡片同宽的 16:9 图区。

        横幅的等比缩放到铺满图区，居中裁掉溢出的部分。更方或竖幅的等比缩放到图区留白以内的高度，两侧空出色场。
        """
        if not cover_path or not cover_path.exists():
            return None
        with Image.open(cover_path) as original:
            cover = original.convert("RGB")
        if cover.width / cover.height >= self.HERO_FILL_RATIO:
            return ImageOps.fit(cover, (self.DEFAULT_CARD_WIDTH, self.HERO_HEIGHT), Image.Resampling.LANCZOS)
        height = self.HERO_HEIGHT - self.HERO_INSET_TOP - self.HERO_INSET_BOTTOM
        return cover.resize((max(1, round(cover.width * height / cover.height)), height), Image.Resampling.LANCZOS)

    @suppress_exception
    def _load_and_resize_cover(self, cover_path: Path | None, content_width: int) -> PILImage | None:
        """封面缩放到内容宽度，高度超过上限时按高度缩小"""
        if not cover_path or not cover_path.exists():
            return None
        with Image.open(cover_path) as original:
            cover = original.convert("RGB")
        width, height = content_width, int(cover.height * content_width / cover.width)
        if height > self.MAX_COVER_HEIGHT:
            width, height = int(width * self.MAX_COVER_HEIGHT / height), self.MAX_COVER_HEIGHT
        if cover.size == (width, height):
            return cover
        return cover.resize((width, height), Image.Resampling.LANCZOS)

    @suppress_exception
    def _load_and_process_avatar(self, avatar: Path | None, size: int) -> PILImage | None:
        """加载头像并裁成圆形，先放大再缩小以得到平滑边缘"""
        if not avatar or not avatar.exists():
            return None
        with Image.open(avatar) as original:
            avatar_img = self._crop_to_square(original.convert("RGBA"))
        temp_size = size * self.AVATAR_UPSCALE_FACTOR
        avatar_img = avatar_img.resize((temp_size, temp_size), Image.Resampling.LANCZOS)
        mask = Image.new("L", (temp_size, temp_size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, temp_size - 1, temp_size - 1), fill=255)
        output = Image.new("RGBA", (temp_size, temp_size), (0, 0, 0, 0))
        output.paste(avatar_img, (0, 0))
        output.putalpha(mask)
        return output.resize((size, size), Image.Resampling.LANCZOS)

    async def _calculate_image_grid_section(self, result: ParseResult, content_width: int) -> ImageGridSection | None:
        """多图宫格铺满内容宽度，2 张和 4 张排两列，其余排三列，超过 9 张时最后一格标注剩余张数"""
        total_images = len(result.img_contents)
        img_contents = result.img_contents[: self.MAX_IMAGES_DISPLAY]
        has_more = total_images > self.MAX_IMAGES_DISPLAY
        remaining_count = total_images - self.MAX_IMAGES_DISPLAY if has_more else 0
        cols = 2 if len(img_contents) in (2, 4) else min(len(img_contents), self.IMAGE_GRID_COLS)
        spacing = self.IMAGE_GRID_SPACING
        cell = (content_width - (cols - 1) * spacing) // cols
        processed_images = []
        for img_content in img_contents:
            img = await self._load_and_process_grid_image(await img_content.get_path(), cell)
            if img is not None:
                processed_images.append(img)
        if not processed_images:
            return None
        rows = (len(processed_images) + cols - 1) // cols
        return ImageGridSection(
            height=self.GRID_GAP + rows * cell + (rows - 1) * spacing,
            images=processed_images,
            cols=cols,
            rows=rows,
            has_more=has_more,
            remaining_count=remaining_count,
        )

    @suppress_exception_async
    async def _load_and_process_grid_image(self, img_path: Path, cell: int) -> PILImage | None:
        """裁成方形后缩放到宫格单元大小"""
        if not img_path.exists():
            return None
        with Image.open(img_path) as original:
            img = self._crop_to_square(original.convert("RGB"))
        return img.resize((cell, cell), Image.Resampling.LANCZOS)

    @staticmethod
    def _crop_to_square(img: PILImage) -> PILImage:
        """居中裁成方形"""
        width, height = img.size
        edge = min(width, height)
        left, top = (width - edge) // 2, (height - edge) // 2
        return img.crop((left, top, left + edge, top + edge))

    # ── 换行 ──

    def _title_lines(self, title: str, content_width: int, font: FontInfo) -> list[str]:
        """标题逐段分行，段内各行长度尽量均匀"""
        lines: list[str] = []
        for paragraph in self._emote_text(title).splitlines():
            lines.extend(self._balanced_lines(paragraph.strip(), content_width, font))
        return lines

    def _balanced_lines(self, title: str, content_width: int, font: FontInfo) -> list[str]:
        """两行标题优先在括号外的标点处断开，其余情况让各行长度尽量均匀"""
        lines = self._wrap_text(title, content_width, font)
        if len(lines) == 2:
            best_score, best_lines = 0.35, None
            depth = 0
            for index in range(1, len(title)):
                previous, current = title[index - 1], title[index]
                if previous in self.OPENING_MARKS:
                    depth += 1
                elif previous in self.CLOSING_BRACKETS:
                    depth = max(0, depth - 1)
                at_mark = previous in self.CLOSING_MARKS or current in self.OPENING_MARKS or previous == " "
                # V4.1、1,000 这类英文和数字中间的标点不断开
                inside_word = self.WORD_CHAR.match(previous) and self.WORD_CHAR.match(current)
                if depth or current in self.CLOSING_MARKS or not at_mark or inside_word:
                    continue
                head, tail = title[:index].rstrip(), title[index:].lstrip()
                head_width, tail_width = font.get_text_width(head), font.get_text_width(tail)
                if max(head_width, tail_width) > content_width:
                    continue
                score = min(head_width, tail_width) / max(head_width, tail_width)
                if score > best_score:
                    best_score, best_lines = score, [head, tail]
            if best_lines:
                return best_lines
        if len(lines) > 1:
            # 收窄到比一整串英文和数字还窄时，这串字会被拆开，所以不收窄到最长的一串以下
            word_widths = [font.get_text_width(word) for word in self.WORD_RUN.findall(title) if word]
            longest_word = max((width for width in word_widths if width <= content_width), default=0)
            low, high = max(content_width // 2, longest_word), content_width
            while low < high:
                middle = (low + high) // 2
                if len(self._wrap_text(title, middle, font)) <= len(lines):
                    high = middle
                else:
                    low = middle + 1
            lines = self._wrap_text(title, low, font)
        return lines

    def _wrap_text(self, text: str | None, max_width: int, font_info: FontInfo) -> list[str]:
        """闭合标点不起行，开引号和开括号不落行尾，英文单词、数字和网址尽量整串换行"""
        if not text:
            return []
        text = self._emote_text(text)
        lines: list[str] = []
        for paragraph in text.splitlines():
            if not paragraph:
                lines.append("")
                continue
            paragraph_lines: list[str] = []
            line = paragraph[0]
            for position in range(1, len(paragraph)):
                char = paragraph[position]
                if font_info.get_text_width(line + char) <= max_width:
                    line += char
                    continue
                # 下一行从 cut 处开始。闭合标点放不下时，连同前一个字一起换行
                cut = len(line.rstrip(self.CLOSING_MARKS)) - 1 if char in self.CLOSING_MARKS else len(line)
                first = line[cut] if 0 <= cut < len(line) else char
                word = self.WORD_TAIL.search(line[:cut]) if cut > 0 and self.WORD_CHAR.match(first) else None
                if word:
                    # 整串写得进一行时整串换到下一行，比一行还长时才在 / @ - 等符号之后断开
                    run = line[word.start() :] + self.WORD_RUN.match(paragraph, position).group()
                    if font_info.get_text_width(run) <= max_width:
                        cut = word.start()
                    else:
                        break_points = [p for p in range(word.start() + 2, cut) if line[p - 1] in self.URL_BREAK_AFTER]
                        if break_points:
                            cut = break_points[-1]
                # 开引号、开括号随后文换行
                while cut > 0 and line[cut - 1] in self.OPENING_MARKS:
                    cut -= 1
                if cut > 0:
                    # 半角空格不留在行尾，也不放在行首
                    paragraph_lines.append(line[:cut].rstrip(" "))
                    line = (line[cut:] + char).lstrip(" ")
                elif char in self.CLOSING_MARKS:
                    # 整行没有可挪的字，标点只好悬在行尾
                    line += char
                else:
                    paragraph_lines.append(line.rstrip(" "))
                    line = char.lstrip(" ")
            if line:
                paragraph_lines.append(line)
            lines.extend(self._settle_orphan(paragraph_lines))
        return lines

    def _settle_orphan(self, lines: list[str]) -> list[str]:
        """段末行只剩一个字时，从上一行挪一个字下来"""
        if len(lines) < 2 or len(lines[-1].rstrip(self.CLOSING_MARKS)) > 1:
            return lines
        previous = lines[-2]
        cut = len(previous) - 1
        if previous[cut] in self.CLOSING_MARKS:
            cut -= 1
        if cut < 2 or not "\u4e00" <= previous[cut] <= "\u9fff" or previous[cut - 1] in self.OPENING_MARKS:
            return lines
        return [*lines[:-2], previous[:cut], previous[cut:] + lines[-1]]

    # ── 绘制 ──

    async def text(self, ctx: RenderContext, xy: tuple[int, int], lines: list[str], font: FontInfo, fill: Color) -> int:
        """绘制文本，支持表情。行高大于字形高度时，多出的行距平分到字形上下。

        含平台表情的行逐段绘制，表情图上下居中于汉字字面。
        """
        x, y = xy
        emotes = CARD_EMOTES.get().images
        if emotes and any(char in emotes for line in lines for char in line):
            for index, line in enumerate(lines):
                line_top = y + index * font.line_height
                cursor = x
                for piece in self.EMOTE_PIECES.findall(line):
                    if piece in emotes:
                        self._paste_emote(ctx, emotes[piece], cursor, line_top, font)
                        cursor += font.emote_width
                    else:
                        await self.text(ctx, (round(cursor), line_top), [piece], font, fill)
                        cursor += self._measure(piece, font)
            return font.line_height * len(lines)
        y += (font.line_height - get_font_height(font.font)) // 2
        await Apilmoji.text(
            ctx.image,
            (x, y),
            lines,
            font.font,
            fill=fill,
            line_height=font.line_height,
            source=self.EMOJI_SOURCE,
        )
        return font.line_height * len(lines)

    def _paste_emote(self, ctx: RenderContext, emote: PILImage, left: float, line_top: int, font: FontInfo) -> None:
        """在 left 处贴一个平台表情，缩放到表情图的边长以内，在行内占的宽度里左右居中"""
        size = round(font.emote_width * EMOTE_FILL)
        glyph = ImageOps.contain(emote, (size, size), Image.Resampling.LANCZOS)
        x = round(left + (font.emote_width - glyph.width) / 2)
        y = round(line_top + self._glyph_middle(font) - glyph.height / 2)
        ctx.image.paste(glyph, (x, y), glyph)

    @staticmethod
    def _glyph_middle(font: FontInfo) -> float:
        """行顶到汉字字面中线的距离"""
        _, top, _, bottom = font.font.getbbox("中")
        return (font.line_height - get_font_height(font.font)) // 2 + (top + bottom) / 2

    async def _page_image(self, result: ParseResult, group: list[SectionData], tones: Tones, *, index: int, count: int) -> PILImage:
        """画出一页。首页的第一块是封面，续页先画顶部窄条，页尾是页脚。

        只有封面的页不铺内页，色场一直铺到页底。
        """
        width = self.DEFAULT_CARD_WIDTH
        bare = len(group) == 1 and isinstance(group[0], CoverSection)
        head_height = self.RUNNING_HEAD_HEIGHT + self.SHEET_PADDING if index else 0
        height = head_height + self._stack_height(group) + self.FOOTER_HEIGHT
        if bare:
            height -= self.SHEET_PADDING + self.FOOTER_GAP
        image = Image.new("RGB", (width, height), self.BG_COLOR)
        ctx = RenderContext(
            result=result,
            image=image,
            draw=ImageDraw.Draw(image),
            left=self.PADDING,
            content_width=width - 2 * self.PADDING,
            tones=tones,
            bare=bare,
            y_pos=head_height,
        )
        if index:
            await self._draw_running_head(ctx)
        await self._draw_sections(ctx, group)
        await self._draw_footer(ctx, index, count)
        return image

    async def _draw_sections(self, ctx: RenderContext, sections: list[SectionData]) -> None:
        for section in sections:
            top = ctx.y_pos
            await self._draw_section(ctx, section, top)
            ctx.y_pos = top + section.height + self.SECTION_SPACING

    async def _draw_section(self, ctx: RenderContext, section: SectionData, top: int) -> None:
        fonts = self.fontset
        match section:
            case CoverSection():
                await self._draw_cover(ctx, section, top)
            case TitleSection():
                await self._draw_ragged(ctx, ctx.left, top + section.top_gap, section.lines, fonts.heading_font, self.TEXT_COLOR)
            case BylineSection():
                right = ctx.left + ctx.content_width
                await self._draw_byline(ctx, top, section.avatar, section.name, section.time_text, right)
            case ParagraphSection():
                await self._draw_paragraph(ctx, section, top)
            case HeadingSection():
                await self._draw_heading(ctx, section, top)
            case QuoteSection():
                await self._draw_quote(ctx, section, top)
            case ListItemSection():
                await self._draw_list_item(ctx, section, top)
            case NoteSection():
                await self.text(ctx, (ctx.left, top + section.top_gap), section.lines, fonts.extra_font, self.EXTRA_COLOR)
            case DividerSection():
                self._draw_divider(ctx, top)
            case FigureSection():
                await self._draw_figure(ctx, section, top)
            case VideoCoverSection():
                self._draw_video_cover(ctx, section, top)
            case LinkSection():
                await self._draw_link(ctx, section, top)
            case ImageGridSection():
                self._draw_grid(ctx, section, top)
            case RepostSection():
                card = section.card
                ctx.image.paste(card, (ctx.left + (ctx.content_width - card.width) // 2, top + self.REPOST_GAP))
            case CommentsLabelSection():
                await self._draw_comments_label(ctx, top)
            case CommentSection():
                await self._draw_comment(ctx, section, top)
            case ReplySection():
                await self._draw_reply(ctx, section, top)

    def _bracket_shift(self, line: str, font: FontInfo) -> float:
        """全角开括号的墨迹偏在右半边，行首遇到时整行左移半个字宽，与上下行的首字对齐"""
        first = line.lstrip("\u3000")[:1]
        return font.cjk_width / 2 if first and first in self.LINE_START_BRACKETS else 0

    async def _draw_ragged(self, ctx: RenderContext, left: int, top: int, lines: list[str], font: FontInfo, color: Color) -> None:
        """标题和小标题逐行左对齐绘制"""
        for index, line in enumerate(lines):
            x = round(left - self._bracket_shift(line, font))
            await self.text(ctx, (x, top + index * font.line_height), [line], font, color)

    def _justify_units(self, line: str) -> list[tuple[str, bool]]:
        """把一行拆成两端对齐时不可拆开的单位，表情和平台表情整个算一个单位。返回 (文字, 是否表情)"""
        units: list[tuple[str, bool]] = []
        for piece in self.EMOTE_PIECES.findall(line):
            if is_emote(piece):
                units.append((piece, True))
            elif not contains_emoji([piece]):
                units.extend((unit, False) for unit in self.JUSTIFY_UNITS.findall(piece))
            else:
                for node in parse_lines([piece])[0]:
                    if node.type is NodeType.EMOJI:
                        units.append((node.content, True))
                    else:
                        units.extend((unit, False) for unit in self.JUSTIFY_UNITS.findall(node.content))
        return units

    async def _draw_block(
        self,
        ctx: RenderContext,
        lines: list[str],
        font: FontInfo,
        left: int,
        top: int,
        width: int,
        color: Color,
        *,
        ragged_last: bool = True,
    ) -> None:
        """逐行两端对齐绘制。

        多出的宽度先分给半角空格，再均分到各字之间。段末行和字间会被拉得过开的行左对齐。
        """
        emoji_width = int(font.font.size)
        glyph_offset = (font.line_height - get_font_height(font.font)) // 2
        for index, line in enumerate(lines):
            y = top + index * font.line_height
            shift = self._bracket_shift(line, font)
            units = self._justify_units(line)
            widths = [
                font.emote_width if is_emote(unit) else emoji_width if is_emoji else font.font.getlength(unit)
                for unit, is_emoji in units
            ]
            slack = width + shift - sum(widths)
            spaces = sum(1 for unit, _ in units if unit == " ")
            space_extra = min(slack / spaces, self.JUSTIFY_MAX_SPACE * font.cjk_width) if spaces and slack > 0 else 0
            gaps = len(units) - 1
            gap = (slack - space_extra * spaces) / gaps if gaps > 0 else 0
            is_last = ragged_last and index == len(lines) - 1
            if is_last or slack <= 0 or gaps < 1 or gap > self.JUSTIFY_MAX_GAP * font.cjk_width:
                await self.text(ctx, (round(left - shift), y), [line], font, color)
                continue
            x = left - shift
            for (unit, is_emoji), unit_width in zip(units, widths):
                if is_emoji:
                    await self.text(ctx, (round(x), y), [unit], font, color)
                else:
                    ctx.draw.text((round(x), y + glyph_offset), unit, font=font.font, fill=color)
                x += unit_width + gap + (space_extra if unit == " " else 0)

    async def _draw_cover(self, ctx: RenderContext, section: CoverSection, top: int) -> None:
        """封面。色场铺到内页圆角之下，其上依次画封面图、平台行、题名和作者，最后压上内页的圆角顶边。

        封面图铺满图区时，色场从图开始渐隐的地方铺起，顶端的反光落在图与色场交接处。这一页没有内页时色场铺到页底。
        """
        fonts = self.fontset
        field_top = top
        if section.hero is not None and section.hero.width == ctx.image.width:
            field_top += section.hero.height - self.HERO_FADE_HEIGHT
        field_bottom = ctx.image.height if ctx.bare else top + section.sheet_top + self.SHEET_RADIUS
        ctx.image.paste(self._field((ctx.image.width, field_bottom - field_top), ctx.tones), (0, field_top))
        if section.hero is not None:
            self._draw_hero(ctx, section, top)
        masthead_top = top + section.masthead_top
        await self._draw_masthead(ctx, masthead_top, self.ICON_SIZE, self.cover_icons, fonts.platform_font, section.time_text)
        title_top = top + section.title_top
        await self._draw_ragged(ctx, ctx.left, title_top, section.title_lines, section.title_font, self.COVER_TEXT_COLOR)
        if section.avatar is not None:
            await self._draw_cover_author(ctx, section, top + section.author_top)
        if not ctx.bare:
            self._draw_sheet_edge(ctx, top + section.sheet_top)

    def _draw_hero(self, ctx: RenderContext, section: CoverSection, top: int) -> None:
        """封面图。铺满图区的图下缘渐隐到色场，缩小居中的图四角裁圆并带投影。视频封面的正中压播放键，时长标在右下角"""
        hero = section.hero
        left = (ctx.image.width - hero.width) // 2
        if hero.width < ctx.image.width:
            y = top + self.HERO_INSET_TOP
            margin = 2 * self.HERO_SHADOW_BLUR
            shadow = self._soft_shadow(hero.size, self.HERO_INSET_RADIUS)
            ctx.image.paste((0, 0, 0), (left - margin, y - margin + self.HERO_SHADOW_OFFSET), shadow)
            ctx.image.paste(hero, (left, y), self._rounded_mask(hero.size, self.HERO_INSET_RADIUS))
            chip_right, chip_bottom = left + hero.width - self.CHIP_MARGIN, y + hero.height - self.CHIP_MARGIN
        else:
            y = top
            fade = self.HERO_FADE_HEIGHT
            ctx.image.paste(hero, (left, y), self._fade_mask(hero.size, fade))
            chip_right, chip_bottom = ctx.left + ctx.content_width, y + hero.height - fade // 2
        if section.hero_is_video:
            badge = self._play_badge(self.PLAY_BADGE_SIZE, self.PLAY_BADGE_FILL, True)
            ctx.image.paste(badge, (left + (hero.width - badge.width) // 2, y + (hero.height - badge.height) // 2), badge)
        if section.duration_text:
            chip = self._duration_chip(section.duration_text)
            ctx.image.paste(chip, (chip_right - chip.width, chip_bottom - chip.height), chip)

    async def _draw_masthead(
        self, ctx: RenderContext, top: int, height: int, icons: dict[str, PILImage], name_font: FontInfo, side: str | None
    ) -> None:
        """封面和续页窄条上的平台行。左侧平台标志和平台名，右侧一行次要文字，都在行高内上下居中"""
        left, right = ctx.left, ctx.left + ctx.content_width
        middle = top + height / 2
        platform = ctx.result.platform
        icon = icons.get(platform.name)
        if icon is not None:
            ctx.image.paste(icon, (left, round(middle - icon.height / 2)), icon)
            left += icon.width + self.ICON_GAP
        if icon is None or platform.name not in self.WORDMARK_PLATFORMS:
            name = platform.display_name
            await self.text(ctx, (left, round(middle - self._glyph_middle(name_font))), [name], name_font, self.COVER_TEXT_COLOR)
            left += name_font.get_text_width(name)
        if not side:
            return
        side_font = self.fontset.meta_font
        side = self._ellipsize(side, right - left - self.MASTHEAD_SIDE_GAP, side_font)
        side_x = round(right - self._measure(side, side_font))
        side_y = round(middle - self._glyph_middle(side_font))
        await self.text(ctx, (side_x, side_y), [side], side_font, self._muted_color(ctx, right - 1, middle))

    def _muted_color(self, ctx: RenderContext, x: int, y: float) -> Color:
        """色场上次要文字的颜色。画布不透明，按所在位置的底色把白字调暗"""
        return blend(ctx.image.getpixel((x, round(y))), self.COVER_TEXT_COLOR, self.COVER_MUTED_ALPHA)

    async def _draw_cover_author(self, ctx: RenderContext, section: CoverSection, top: int) -> None:
        """封面上的作者行，头像带白色外圈。没有题名时头像和名字放大"""
        avatar = section.avatar
        size = avatar.width
        ring = self._ring(size + 4, (255, 255, 255, 230), 2)
        ctx.image.paste(avatar, (ctx.left, top), avatar)
        ctx.image.paste(ring, (ctx.left - 2, top - 2), ring)
        font = self.fontset.author_font if section.title_lines else self.fontset.lead_font
        name = self._ellipsize(section.author, ctx.content_width - size - self.AVATAR_GAP, font)
        name_y = round(top + size / 2 - self._glyph_middle(font))
        await self.text(ctx, (ctx.left + size + self.AVATAR_GAP, name_y), [name], font, self.COVER_TEXT_COLOR)

    def _draw_sheet_edge(self, ctx: RenderContext, top: int) -> None:
        """白色内页的圆角顶边，压在色场上。色场只铺到圆角以下，这条白边的下半截落在白底上"""
        radius = self.SHEET_RADIUS
        ctx.image.paste(self.BG_COLOR, (0, top), self._rounded_mask((ctx.image.width, 2 * radius), radius))

    async def _draw_running_head(self, ctx: RenderContext) -> None:
        """续页顶部的窄条，色调与封面相同。左侧平台标志和平台名，右侧写标题，没有标题时写作者"""
        result = ctx.result
        height = self.RUNNING_HEAD_HEIGHT
        ctx.image.paste(self._field((ctx.image.width, height + self.SHEET_RADIUS), ctx.tones), (0, 0))
        side = result.title or (result.author.name if result.author is not None else None)
        await self._draw_masthead(ctx, 0, height, self.running_icons, self.fontset.running_font, side)
        self._draw_sheet_edge(ctx, height)

    async def _draw_footer(self, ctx: RenderContext, index: int, count: int) -> None:
        """页脚。左侧署「解析港湾」，多页时右侧标页码。

        内页直接铺到页底，页脚上方一道细线，从左端的本卡色调渐变到右端的浅灰，文字用灰色。
        只有封面的页没有内页，文字写在色场上。
        """
        font = self.fontset.footer_font
        left, right = ctx.left, ctx.left + ctx.content_width
        top = ctx.image.height - self.FOOTER_ROW_HEIGHT
        middle = top + self.FOOTER_ROW_HEIGHT / 2
        if not ctx.bare:
            rule_size = (ctx.content_width, self.FOOTER_RULE_WIDTH)
            ctx.draw.rectangle((left, top, right - 1, top + self.FOOTER_RULE_WIDTH - 1), fill=self.RULE_COLOR)
            ramp = self._fade_ramp().transpose(Image.Transpose.ROTATE_90)
            ctx.image.paste(ctx.tones.accent, (left, top), ramp.resize(rule_size, Image.Resampling.BICUBIC))
        y = round(middle - self._glyph_middle(font))
        color = self._muted_color(ctx, left, middle) if ctx.bare else self.EXTRA_COLOR
        await self.text(ctx, (left, y), [self.BRAND_NAME], font, color)
        if count > 1:
            label = f"{index + 1} / {count}"
            label_x = round(right - self._measure(label, font))
            color = self._muted_color(ctx, right - 1, middle) if ctx.bare else self.EXTRA_COLOR
            await self.text(ctx, (label_x, y), [label], font, color)

    async def _draw_byline(self, ctx: RenderContext, top: int, avatar: PILImage, name: str, time_text: str | None, right: int) -> None:
        """转发内容和评论的署名，头像之后是昵称和发布时间。right 是这一行可用范围的右端"""
        size = avatar.width
        ring = self._ring(size, (*self.RULE_COLOR, 255), 1.5)
        ctx.image.paste(avatar, (ctx.left, top), avatar)
        ctx.image.paste(ring, (ctx.left, top), ring)
        middle = top + size / 2
        name_font, time_font = self.fontset.byline_font, self.fontset.meta_font
        name_x = ctx.left + size + self.AVATAR_GAP
        available = right - name_x
        if time_text:
            available -= time_font.get_text_width(time_text) + self.BYLINE_TIME_GAP
        name = self._ellipsize(name, available, name_font)
        await self.text(ctx, (name_x, round(middle - self._glyph_middle(name_font))), [name], name_font, self.TEXT_COLOR)
        if time_text:
            time_x = round(name_x + self._measure(name, name_font)) + self.BYLINE_TIME_GAP
            time_y = round(middle - self._glyph_middle(time_font))
            await self.text(ctx, (time_x, time_y), [time_text], time_font, self.EXTRA_COLOR)

    async def _draw_comments_label(self, ctx: RenderContext, top: int) -> None:
        """评论区的栏目名，上方一道横贯内容区的细线"""
        rule_top = top + self.COMMENTS_GAP
        rule_bottom = rule_top + self.FOOTER_RULE_WIDTH
        ctx.draw.rectangle((ctx.left, rule_top, ctx.left + ctx.content_width - 1, rule_bottom - 1), fill=self.RULE_COLOR)
        label_top = rule_bottom + self.COMMENTS_LABEL_GAP
        await self.text(ctx, (ctx.left, label_top), [self.COMMENTS_LABEL], self.fontset.link_font, self.TEXT_COLOR)

    async def _draw_likes(self, ctx: RenderContext, likes_text: str | None, middle: float) -> int:
        """在内容区右端画点赞图标和点赞数，上下居中于 middle。返回这一组的左端，没有点赞数时不画"""
        right = ctx.left + ctx.content_width
        if likes_text is None:
            return right
        font = self.fontset.meta_font
        text_x = round(right - self._measure(likes_text, font))
        await self.text(ctx, (text_x, round(middle - self._glyph_middle(font))), [likes_text], font, self.EXTRA_COLOR)
        icon = self.like_icon
        icon_x = text_x - self.LIKE_ICON_GAP - icon.width
        ctx.image.paste(self.EXTRA_COLOR, (icon_x, round(middle - icon.height / 2)), icon)
        return icon_x

    async def _draw_comment(self, ctx: RenderContext, section: CommentSection, top: int) -> None:
        """一条热门评论。署名行右端是点赞数，正文退到昵称的位置"""
        avatar = section.avatar
        row_top = top + self.COMMENT_GAP
        likes_left = await self._draw_likes(ctx, section.likes_text, row_top + avatar.height / 2)
        await self._draw_byline(ctx, row_top, avatar, section.name, section.time_text, likes_left - self.BYLINE_TIME_GAP)
        text_x = ctx.left + avatar.width + self.AVATAR_GAP
        text_top = row_top + avatar.height + self.COMMENT_TEXT_GAP
        await self._draw_ragged(ctx, text_x, text_top, section.lines, self.fontset.quote_font, self.TEXT_COLOR)

    async def _draw_reply(self, ctx: RenderContext, section: ReplySection, top: int) -> None:
        """一条楼中楼。昵称之后是回复时间，右端是点赞数，下面是回复的内容。左侧的竖线与上一条楼中楼的相连"""
        name_font, time_font = self.fontset.reply_font, self.fontset.meta_font
        rule_x = ctx.left + self.COMMENT_AVATAR_SIZE + self.AVATAR_GAP
        name_top = top + self.REPLY_GAP
        rule_top = top - self.SECTION_SPACING if section.joins_previous else name_top
        ctx.draw.rectangle((rule_x, rule_top, rule_x + self.RULE_WIDTH - 1, top + section.height - 1), fill=ctx.tones.tint)
        text_x = rule_x + self.REPLY_TEXT_X
        middle = name_top + self._glyph_middle(name_font)
        likes_left = await self._draw_likes(ctx, section.likes_text, middle)
        available = likes_left - self.BYLINE_TIME_GAP - text_x
        if section.time_text:
            available -= time_font.get_text_width(section.time_text) + self.BYLINE_TIME_GAP
        name = self._ellipsize(section.name, available, name_font)
        await self.text(ctx, (text_x, name_top), [name], name_font, self.QUOTE_COLOR)
        if section.time_text:
            time_x = round(text_x + self._measure(name, name_font)) + self.BYLINE_TIME_GAP
            time_y = round(middle - self._glyph_middle(time_font))
            await self.text(ctx, (time_x, time_y), [section.time_text], time_font, self.EXTRA_COLOR)
        text_top = name_top + name_font.line_height
        await self._draw_ragged(ctx, text_x, text_top, section.lines, self.fontset.quote_font, self.QUOTE_COLOR)

    async def _draw_paragraph(self, ctx: RenderContext, section: ParagraphSection, top: int) -> None:
        font = self.fontset.text_font
        y = top + section.top_gap
        left, width = ctx.left, ctx.content_width
        if section.mark:
            # 段首符号画在首字位置，正文各行与首字之后对齐
            if not section.continued:
                self._draw_leader_mark(ctx, section.mark, left, y, font)
            left += font.cjk_width
            width -= font.cjk_width
        await self._draw_block(ctx, section.lines, font, left, y, width, self.TEXT_COLOR, ragged_last=not section.open_end)

    def _draw_leader_mark(self, ctx: RenderContext, mark: str, left: int, top: int, font: FontInfo) -> None:
        """段首符号改用本卡色调。圆点与列表记号一致，其余几何符号缩小，※ 保持原大"""
        middle_y = top + self._glyph_middle(font)
        if mark in "●•":
            dot = self._disc(self.LIST_DOT_SIZE, ctx.tones.accent)
            ctx.image.paste(dot, (round(left + (font.cjk_width - dot.width) / 2), round(middle_y - dot.height / 2)), dot)
            return
        mark_font = font.font if mark == "※" else self.fontset.mark_font
        x0, y0, x1, y1 = mark_font.getbbox(mark)
        position = (round(left + font.cjk_width / 2 - (x0 + x1) / 2), round(middle_y - (y0 + y1) / 2))
        ctx.draw.text(position, mark, font=mark_font, fill=ctx.tones.accent)

    async def _draw_heading(self, ctx: RenderContext, section: HeadingSection, top: int) -> None:
        """一级小标题上方压一道本卡色调的短色条，下级小标题只用粗体"""
        y = top + section.top_gap
        font = self.fontset.heading_font if section.major else self.fontset.subheading_font
        if section.major and not section.continued:
            bar_width, bar_height = self.HEADING_BAR_SIZE
            bar_bottom = y - self.HEADING_BAR_GAP
            bar = (ctx.left, bar_bottom - bar_height, ctx.left + bar_width - 1, bar_bottom - 1)
            ctx.draw.rectangle(bar, fill=ctx.tones.accent)
        await self._draw_ragged(ctx, ctx.left, y, section.lines, font, self.TEXT_COLOR)

    async def _draw_quote(self, ctx: RenderContext, section: QuoteSection, top: int) -> None:
        """引用左侧一道浅色竖线，文字退两格，字号略小。同一引用的各段竖线相连"""
        font = self.fontset.quote_font
        y = top + section.top_gap
        bottom = top + section.height
        rule_top = top if section.joins_previous or section.continued else y + 6
        rule_bottom = bottom + self.SECTION_SPACING if section.joins_next or section.open_end else bottom - 6
        rule_x = ctx.left + self.QUOTE_RULE_X
        ctx.draw.rectangle((rule_x, rule_top, rule_x + self.RULE_WIDTH - 1, rule_bottom), fill=ctx.tones.tint)
        left = ctx.left + self.QUOTE_TEXT_X
        width = ctx.content_width - self.QUOTE_TEXT_X
        await self._draw_block(ctx, section.lines, font, left, y, width, self.QUOTE_COLOR, ragged_last=not section.open_end)

    async def _draw_list_item(self, ctx: RenderContext, section: ListItemSection, top: int) -> None:
        font = self.fontset.text_font
        y = top + section.top_gap
        marker_left = ctx.left + section.marker_x
        if section.marker and not section.continued:
            await self.text(ctx, (marker_left, y), [section.marker], font, ctx.tones.accent)
        elif not section.continued:
            dot = self._disc(self.LIST_DOT_SIZE, ctx.tones.accent)
            ctx.image.paste(dot, (marker_left + 4, y + round(self._glyph_middle(font) - dot.height / 2)), dot)
        left = ctx.left + section.text_x
        width = ctx.content_width - section.text_x
        await self._draw_block(ctx, section.lines, font, left, y, width, self.TEXT_COLOR, ragged_last=not section.open_end)

    def _draw_divider(self, ctx: RenderContext, top: int) -> None:
        """分隔线，居中的三个小圆点"""
        dot = self._disc(self.DIVIDER_DOT_SIZE, ctx.tones.tint)
        center_x = ctx.left + ctx.content_width // 2
        y = top + (self.DIVIDER_HEIGHT - dot.height) // 2
        for offset in (-self.DIVIDER_DOT_STEP, 0, self.DIVIDER_DOT_STEP):
            ctx.image.paste(dot, (center_x + offset - dot.width // 2, y), dot)

    def _paste_rounded(self, ctx: RenderContext, image: PILImage, left: int, top: int, radius: int) -> None:
        """贴圆角图片，并沿边缘压一道极浅的暗线，白底图片在白色页面上也有清楚的边界。

        带透明区域的图片（贴纸、装饰分隔图）按原样贴上，不裁圆角也不压线。
        """
        if image.mode == "RGBA" and image.getextrema()[3][0] < 255:
            ctx.image.paste(image, (left, top), image)
            return
        outer = self._rounded_mask(image.size, radius)
        ctx.image.paste(image, (left, top), outer)
        if min(image.size) < 3:
            return
        inner = Image.new("L", image.size, 0)
        inner.paste(self._rounded_mask((image.width - 2, image.height - 2), radius - 1), (1, 1))
        edge = ImageChops.subtract(outer, inner).point(lambda value: value * self.IMAGE_EDGE_ALPHA // 255)
        ctx.image.paste((0, 0, 0), (left, top), edge)

    async def _draw_figure(self, ctx: RenderContext, section: FigureSection, top: int) -> None:
        y = top + self.FIGURE_GAP
        image = section.image
        left = ctx.left + (ctx.content_width - image.width) // 2
        self._paste_rounded(ctx, image, left, y, self.IMAGE_RADIUS)
        y += image.height + self.CAPTION_GAP
        font = self.fontset.extra_font
        for line in section.caption_lines:
            line_x = ctx.left + (ctx.content_width - font.get_text_width(line)) // 2
            await self.text(ctx, (line_x, y), [line], font, self.EXTRA_COLOR)
            y += font.line_height

    def _duration_chip(self, text: str) -> PILImage:
        font = self.fontset.extra_font.font
        left, _, right, _ = font.getbbox(text)
        width, height = right - left + 22, 34
        chip = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        chip.paste((0, 0, 0, 150), (0, 0), self._rounded_mask(chip.size, self.THUMBNAIL_RADIUS))
        ImageDraw.Draw(chip).text((width / 2, height / 2), text, font=font, fill=self.BG_COLOR, anchor="mm")
        return chip

    def _draw_video_cover(self, ctx: RenderContext, section: VideoCoverSection, top: int) -> None:
        """转发内容里的视频封面，居中压播放键，右下角标时长"""
        cover = section.cover
        y = top + self.VIDEO_COVER_GAP
        left = ctx.left + (ctx.content_width - cover.width) // 2
        self._paste_rounded(ctx, cover, left, y, self.IMAGE_RADIUS)
        badge = self._play_badge(self.PLAY_BADGE_SIZE, self.PLAY_BADGE_FILL, True)
        ctx.image.paste(badge, (left + (cover.width - badge.width) // 2, y + (cover.height - badge.height) // 2), badge)
        if section.duration_text:
            chip = self._duration_chip(section.duration_text)
            chip_x = left + cover.width - chip.width - self.CHIP_MARGIN
            chip_y = y + cover.height - chip.height - self.CHIP_MARGIN
            ctx.image.paste(chip, (chip_x, chip_y), chip)

    async def _draw_link(self, ctx: RenderContext, section: LinkSection, top: int) -> None:
        y = top + self.LINK_GAP
        bottom = top + section.height
        panel = self._rounded_mask((ctx.content_width, bottom - y), self.PANEL_RADIUS)
        ctx.image.paste(self.PANEL_COLOR, (ctx.left, y), panel)
        text_x = ctx.left + self.LINK_PADDING
        if section.is_video:
            badge = self._play_badge(self.LINK_ICON_SIZE, (*ctx.tones.accent, 255), False)
            ctx.image.paste(badge, (text_x, y + (bottom - y - badge.height) // 2), badge)
            text_x += badge.width + self.LINK_PADDING
        text_y = y + self.LINK_PADDING
        text_y += await self.text(ctx, (text_x, text_y), [section.title], self.fontset.link_font, self.TEXT_COLOR)
        await self.text(ctx, (text_x, text_y), [section.url], self.fontset.extra_font, self.EXTRA_COLOR)

    def _draw_grid(self, ctx: RenderContext, section: ImageGridSection, top: int) -> None:
        """宫格从内容区左缘排起，每格圆角"""
        spacing = self.IMAGE_GRID_SPACING
        cell = section.images[0].width
        grid_top = top + self.GRID_GAP
        for index, image in enumerate(section.images):
            row, column = divmod(index, section.cols)
            x = ctx.left + column * (cell + spacing)
            y = grid_top + row * (cell + spacing)
            self._paste_rounded(ctx, image, x, y, self.THUMBNAIL_RADIUS)
            if section.has_more and index == len(section.images) - 1:
                self._draw_more_indicator(ctx, x, y, cell, section.remaining_count)

    def _draw_more_indicator(self, ctx: RenderContext, x: int, y: int, cell: int, count: int) -> None:
        """宫格最后一格压暗并标注剩余张数"""
        shade = self._rounded_mask((cell, cell), self.THUMBNAIL_RADIUS).point(lambda value: value * 100 // 255)
        ctx.image.paste((0, 0, 0), (x, y), shade)
        font = self.fontset.indicator_font.font
        ctx.draw.text((x + cell / 2, y + cell / 2), f"+{count}", fill=(255, 255, 255), font=font, anchor="mm")

    # ── 编码 ──

    async def _encode_page_under_limit(self, image: PILImage, *, max_bytes: int) -> Path:
        """逐级缩放和重编码，直到不超过字节上限"""
        safe_target = int(max_bytes * 0.95)
        working = image.convert("RGB")
        for scale, quality in ((1.0, 95), (0.9, 90), (0.8, 85), (0.7, 80), (0.6, 75)):
            if scale == 1.0:
                candidate = working.copy()
            else:
                size = (max(1, int(working.width * scale)), max(1, int(working.height * scale)))
                candidate = working.resize(size, Image.Resampling.LANCZOS)
            buf = BytesIO()
            fmt = "PNG" if quality == 95 else "JPEG"
            kwargs = {"optimize": True} if fmt == "PNG" else {"quality": quality, "optimize": True}
            await asyncio.to_thread(candidate.save, buf, format=fmt, **kwargs)
            candidate.close()
            raw = buf.getvalue()
            if len(raw) <= max_bytes and (len(raw) <= safe_target or scale == 0.6):
                suffix = ".png" if fmt == "PNG" else ".jpg"
                cache = self.cfg.cache_dir / f"card_{uuid.uuid4().hex}{suffix}"
                async with aiofiles.open(cache, "wb") as fp:
                    await fp.write(raw)
                working.close()
                return cache
        working.close()
        raise ValueError("卡片页经优化、缩放和重编码后仍超过实际字节上限")

