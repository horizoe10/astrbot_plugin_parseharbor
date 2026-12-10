"""卡片渲染。

卡片采用宣纸样式，思源宋体可变字体，米白底色，朱砂点缀，四周文武线边框。
首页依次为书眉、题名、署名、正文、转发和落款。长卡按块分页，续页顶部写平台和标题。
"""

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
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
from PIL import Image, ImageDraw, ImageFont

from astrbot.api import logger

from .config import PluginConfig
from .data import GraphicsContent, MediaContent, ParseResult, TextContent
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

P = ParamSpec("P")
T = TypeVar("T")

Color = tuple[int, int, int]
PILImage = Image.Image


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


CHINESE_DIGITS = "〇一二三四五六七八九"


def chinese_number(value: int) -> str:
    """页码数字，百页以上保留阿拉伯数字"""
    if value < 10:
        return CHINESE_DIGITS[value]
    if value >= 100:
        return str(value)
    tens, ones = divmod(value, 10)
    return ("" if tens == 1 else CHINESE_DIGITS[tens]) + "十" + (CHINESE_DIGITS[ones] if ones else "")


def supersampled(size: tuple[int, int], paint: Callable[[ImageDraw.ImageDraw, int], None]) -> PILImage:
    """按 4 倍尺寸绘制后缩小，让小图形边缘平滑"""
    scale = 4
    canvas = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
    paint(ImageDraw.Draw(canvas), scale)
    return canvas.resize(size, Image.Resampling.LANCZOS)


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
        """汉字和表情按字号宽度计算，表情宽度与 apilmoji 绘制时一致"""
        if "\u4e00" <= char <= "\u9fff" or char in UNICODE_EMOJI_SET:
            return self.cjk_width
        return self.get_char_width(char)

    def get_text_width(self, text: str) -> int:
        """计算文本宽度（像素）"""
        return sum(self.get_char_width_fast(char) for char in text)


@dataclass(eq=False, frozen=True, slots=True)
class FontSet:
    """各角色字体，均取自同一个可变字体的不同字重和字号"""

    title_font: FontInfo
    heading_font: FontInfo
    subheading_font: FontInfo
    byline_font: FontInfo
    text_font: FontInfo
    quote_font: FontInfo
    extra_font: FontInfo
    indicator_font: FontInfo
    mark_font: ImageFont.FreeTypeFont
    """段首几何记号，只取字形"""


@dataclass(frozen=True, slots=True)
class Layout:
    """一次分区计算的排版参数。

    渲染器全局只有一个实例，多张卡可能同时在渲染，所以这些参数随调用传递，不放在实例上。
    """

    content_width: int
    in_repost: bool
    indent: bool
    """文章正文段落首行空两格"""
    major_level: int
    """文中最高一级小标题的级别，这一级带朱砂菱形，更低的级别字号略小"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class SectionData:
    """卡片中的一块。高度包含这一块自带的段前留白"""

    height: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class BandSection(SectionData):
    """首页书眉，左侧平台，右侧发布时间"""

    platform_name: str
    label: str
    time_text: str | None


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class TitleSection(SectionData):
    lines: list[str]
    top_gap: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class BylineSection(SectionData):
    """署名。转发框里没有书眉，发布时间跟在作者名后面"""

    avatar: PILImage | None
    name: str
    time_text: str | None
    top_gap: int


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class HeadRuleSection(SectionData):
    """题名区收尾的细线"""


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
    """正文段落。以 ●、■、※ 等符号起头时，符号改画成朱砂记号，各行与首字对齐"""

    mark: str = ""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class HeadingSection(LinesSection):
    major: bool
    """最高一级小标题带朱砂菱形，下级小标题字号略小、不缩进"""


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
    """转发框末尾的附注"""


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class DividerSection(SectionData):
    pass


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class FigureSection(SectionData):
    """装裱整图，图注居中"""

    image: PILImage
    caption_lines: list[str] = field(default_factory=list)


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class VideoCoverSection(SectionData):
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
    """转发内容另画成一张小卡"""

    card: PILImage


@dataclass(eq=False, frozen=True, slots=True, kw_only=True)
class ColophonSection(SectionData):
    """落款，左侧附注，右侧钤印"""

    note_lines: list[str]


@dataclass
class RenderContext:
    """绘制一张画布时的状态"""

    result: ParseResult
    image: PILImage
    draw: ImageDraw.ImageDraw
    left: int
    """内容区左边距"""
    content_width: int
    y_pos: int = 0
    """当前绘制位置"""


class Renderer:
    """统一的渲染器，将解析结果转换为卡片图片"""

    # 页面
    DEFAULT_CARD_WIDTH = 800
    PADDING = 52
    """页面内边距，文武线画在边距之内"""
    SECTION_SPACING = 6
    """相邻两块之间的最小间距，各块自带的段前留白另算"""
    FOOTER_HEIGHT = 48
    """多页卡片底部页码区高度"""
    MAX_PAGE_BODY_HEIGHT = 12000 - 2 * PADDING - 128
    """单页正文最大高度，留出书眉和页码的位置后整页不超过 12000 像素"""

    # 书眉与题名区
    BAND_LOGO_HEIGHT = 22
    BAND_RULE_GAP = 9
    WORDMARK_RATIO = 1.8
    """图标宽高比达到这个值时视为带平台名的字标，书眉不再重复平台名"""
    RUNNING_HEAD_GAP = 16
    TITLE_GAP = 20
    BYLINE_GAP = 12
    HEAD_RULE_GAP = 14
    HEAD_RULE_HEIGHT = 32
    AVATAR_SIZE = 48
    AVATAR_UPSCALE_FACTOR = 2
    """头像圆形裁剪的超采样倍数"""

    # 正文各块的段前留白
    PARAGRAPH_GAP = 8
    HEADING_GAP = 26
    SUBHEADING_GAP = 16
    HEADING_INDENT = 26
    """一级小标题文字在朱砂菱形之后的缩进"""
    QUOTE_GAP = 10
    QUOTE_PARAGRAPH_GAP = 10
    QUOTE_RULE_X = 26
    QUOTE_TEXT_X = 52
    LIST_MARKER_X = 52
    LIST_NEST_INDENT = 26
    LIST_ITEM_GAP = 2
    DIVIDER_HEIGHT = 52
    FIGURE_GAP = 16
    CAPTION_GAP = 10
    LINK_GAP = 8
    COVER_GAP = 6
    GRID_GAP = 8
    REPOST_GAP = 10
    REPOST_INNER_PADDING = 24
    COLOPHON_GAP = 28
    NOTE_RULE_LENGTH = 48
    NOTE_RULE_GAP = 12

    # 图片与链接卡
    IMAGE_MAT = 7
    """图片四周的装裱留白"""
    MAX_COVER_HEIGHT = 800
    COVER_BADGE_SIZE = 96
    LINK_PADDING = 16
    LINK_ICON_SIZE = 48
    SEAL_SIZE = 64
    IMAGE_3_GRID_SIZE = 300
    IMAGE_2_GRID_SIZE = 400
    IMAGE_GRID_SPACING = 6
    MAX_IMAGES_DISPLAY = 9
    IMAGE_GRID_COLS = 3

    # 颜色
    BG_COLOR: ClassVar[Color] = (246, 241, 231)
    TEXT_COLOR: ClassVar[Color] = (43, 38, 34)
    EXTRA_COLOR: ClassVar[Color] = (128, 116, 103)
    ACCENT_COLOR: ClassVar[Color] = (176, 58, 46)
    """朱砂，用于记号、播放键和印章"""
    RULE_COLOR: ClassVar[Color] = (217, 204, 184)
    MAT_COLOR: ClassVar[Color] = (251, 248, 241)
    FRAME_COLOR: ClassVar[Color] = (150, 134, 116)
    LINK_BG_COLOR: ClassVar[Color] = (239, 231, 216)
    LINK_BORDER_COLOR: ClassVar[Color] = (221, 208, 188)
    REPOST_BG_COLOR: ClassVar[Color] = (241, 234, 221)
    REPOST_BORDER_COLOR: ClassVar[Color] = (221, 208, 188)
    QUOTE_COLOR: ClassVar[Color] = (96, 86, 77)
    QUOTE_RULE_COLOR: ClassVar[Color] = (205, 190, 166)

    # 字体
    FONT_SPECS: ClassVar[dict[str, tuple[int, int, float]]] = {
        "title": (700, 34, 1.45),
        "heading": (600, 29, 1.5),
        "subheading": (600, 27, 1.5),
        "byline": (600, 25, 1.3),
        "text": (500, 26, 1.8),
        "quote": (500, 24, 1.75),
        "extra": (500, 22, 1.55),
        "indicator": (600, 60, 1.25),
    }
    """字体角色对应 (字重, 字号, 行高倍数)"""
    MARK_FONT_SPEC = (500, 13)
    SEAL_FONT_WEIGHT = 700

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
    UNINDENTED = re.compile(r"(?:• |\d+\. |引用：|[▌▍▎■□▪●○◆◇♦★☆※▶►✦❖])")
    """列表、引用和以符号起头的段落不缩进"""
    NUMBERED_HEADING = re.compile(r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})(?:、|．|\.(?!\d))")
    """「1、全新剧情」这类带编号的小节名"""
    SENTENCE_MARKS = "，。！？；：,;!?"
    WORD_TAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9:./%@_?&=#~+-]*$")
    WORD_CHAR = re.compile(r"[A-Za-z0-9:./%@_?&=#~+-]")
    WORD_RUN = re.compile(r"[A-Za-z0-9:./%@_?&=#~+-]*")
    """英文单词、数字、日期和网址里的字符，这些连续字符尽量整串换行"""
    URL_BREAK_AFTER = "/@-_?&=#"
    """比一整行还长的网址和邮箱在这些字符之后断行"""
    JUSTIFY_UNITS = re.compile(r"\u3000+|[!-~]+|.")
    """两端对齐时不可拆开的单位，连续的半角字符（英文、数字、网址）算一个"""
    JUSTIFY_MAX_SPACE = 0.33
    """两端对齐时每个半角空格最多加宽的比例（相对字号），多出的宽度先分给空格"""
    JUSTIFY_MAX_GAP = 0.25
    """两端对齐时每个字间最多加宽的比例（相对字号），超过时这一行左对齐"""

    # 资源
    RESOURCES_DIR: ClassVar[Path] = Path(__file__).parent / "resources"
    LOGOS_DIR: ClassVar[Path] = RESOURCES_DIR / "logos"
    FONT_PATH: ClassVar[Path] = RESOURCES_DIR / "fonts" / "NotoSerifSC-VF.ttf"
    """思源宋体可变字体，按路径加载，各字号共用同一份字体文件"""

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.EMOJI_SOURCE = EmojiCDNSource(
            base_url=self.cfg.emoji_cdn,
            style=self.cfg.emoji_style,
            cache_dir=self.cfg.cache_dir / "emojis",
        )

    # ── 资源 ──

    @classmethod
    def load_resources(cls):
        """加载字体、平台图标和装饰图形"""
        cls._load_fonts()
        cls._load_platform_logos()
        cls._load_ornaments()

    @classmethod
    def _load_font(cls, weight: int, size: int) -> ImageFont.FreeTypeFont:
        font = ImageFont.truetype(str(cls.FONT_PATH), size)
        font.set_variation_by_axes([weight])
        return font

    @classmethod
    def _load_fonts(cls):
        infos = {}
        for role, (weight, size, spacing) in cls.FONT_SPECS.items():
            font = cls._load_font(weight, size)
            infos[f"{role}_font"] = FontInfo(
                font=font,
                line_height=max(get_font_height(font), round(size * spacing)),
                cjk_width=size,
            )
        cls.fontset = FontSet(**infos, mark_font=cls._load_font(*cls.MARK_FONT_SPEC))
        logger.debug(f"加载字体「{cls.FONT_PATH.name}」成功")

    @classmethod
    def _load_platform_logos(cls) -> None:
        """平台图标统一缩放到书眉高度"""
        cls.band_logos: dict[str, PILImage] = {}
        height = cls.BAND_LOGO_HEIGHT
        for path in cls.LOGOS_DIR.rglob("*.png"):
            try:
                with Image.open(path) as img:
                    logo = img.convert("RGBA")
            except Exception:
                continue
            size = (max(1, round(logo.width * height / logo.height)), height)
            cls.band_logos[path.stem] = logo.resize(size, Image.Resampling.LANCZOS)

    @classmethod
    def _load_ornaments(cls) -> None:
        """预先画好印章、记号、播放键和头像描边"""
        cls.seal_image = cls._paint_seal()
        cls.heading_diamond = cls._paint_diamond(13)
        cls.divider_diamond = cls._paint_diamond(9)
        cls.list_dot = cls._paint_dot(7)
        cls.link_badge = cls._paint_play_badge(cls.LINK_ICON_SIZE, ring=False)
        cls.cover_badge = cls._paint_play_badge(cls.COVER_BADGE_SIZE, ring=True)
        cls.avatar_ring = cls._paint_avatar_ring()

    @classmethod
    def _paint_seal(cls) -> PILImage:
        """「解析港湾」四字朱文印，右列自上而下读「解析」，左列读「港湾」"""
        size = cls.SEAL_SIZE

        def paint(draw, scale):
            edge = size * scale
            border = 3 * scale
            draw.rounded_rectangle((0, 0, edge - 1, edge - 1), radius=border, outline=cls.ACCENT_COLOR, width=border)
            inset = 2 * border
            cell = (edge - 2 * inset) / 2
            font = cls._load_font(cls.SEAL_FONT_WEIGHT, round(cell * 0.94))
            for char, column, row in (("解", 1, 0), ("析", 1, 1), ("港", 0, 0), ("湾", 0, 1)):
                left, top, right, bottom = font.getbbox(char)
                center_x = inset + cell * (column + 0.5)
                center_y = inset + cell * (row + 0.5)
                draw.text((center_x - (left + right) / 2, center_y - (top + bottom) / 2), char, font=font, fill=cls.ACCENT_COLOR)

        return supersampled((size, size), paint)

    @classmethod
    def _paint_diamond(cls, size: int) -> PILImage:
        def paint(draw, scale):
            edge = size * scale
            draw.polygon([(edge / 2, 0), (edge, edge / 2), (edge / 2, edge), (0, edge / 2)], fill=cls.ACCENT_COLOR)

        return supersampled((size, size), paint)

    @classmethod
    def _paint_dot(cls, size: int) -> PILImage:
        def paint(draw, scale):
            draw.ellipse((0, 0, size * scale - 1, size * scale - 1), fill=cls.ACCENT_COLOR)

        return supersampled((size, size), paint)

    @classmethod
    def _paint_play_badge(cls, size: int, ring: bool) -> PILImage:
        def paint(draw, scale):
            edge = size * scale
            draw.ellipse((0, 0, edge - 1, edge - 1), fill=(*cls.ACCENT_COLOR, 235))
            if ring:
                draw.ellipse((0, 0, edge - 1, edge - 1), outline=(*cls.BG_COLOR, 220), width=2 * scale)
            triangle = [(edge * 0.40, edge * 0.28), (edge * 0.40, edge * 0.72), (edge * 0.74, edge * 0.50)]
            draw.polygon(triangle, fill=cls.BG_COLOR)

        return supersampled((size, size), paint)

    @classmethod
    def _paint_avatar_ring(cls) -> PILImage:
        size = cls.AVATAR_SIZE + 2

        def paint(draw, scale):
            draw.ellipse((0, 0, size * scale - 1, size * scale - 1), outline=cls.RULE_COLOR, width=round(1.5 * scale))

        return supersampled((size, size), paint)

    # ── 对外接口 ──

    async def render_card(self, result: ParseResult, *, max_bytes: int | None = None) -> list[Path]:
        """渲染有序卡片页，并对每个编码文件执行真实字节验收。"""
        max_bytes = max_bytes or self.cfg.rendered_image_max_bytes
        groups = await self._card_groups(result)
        while groups:
            pages: list[Path] = []
            completed = False
            try:
                for index, group in enumerate(groups):
                    band = await self._page_image(result, group, show_source=index > 0, show_footer=len(groups) > 1)
                    try:
                        pages.append(
                            await self._encode_page_under_limit(band, index=index + 1, count=len(groups), max_bytes=max_bytes)
                        )
                    except ValueError:
                        split = self._split_page_group(group)
                        if split is None or len(groups) >= 1000:
                            raise
                        groups[index : index + 1] = list(split)
                        break
                    finally:
                        band.close()
                else:
                    completed = True
                    return pages
            finally:
                if not completed:
                    for path in pages:
                        path.unlink(missing_ok=True)
        raise ValueError("没有可渲染内容")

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

    async def _card_groups(self, result: ParseResult) -> list[list[SectionData]]:
        """在分配画布前按块分页。

        放不下的块整块移到下一页。比一整页还高的文字块先填满当前页剩余的位置，余下的行接到下一页。
        分好后再调整页尾，小标题随下文换页，落款不单独成页。
        """
        limit = self.MAX_PAGE_BODY_HEIGHT
        sections = await self._calculate_sections(result, self.DEFAULT_CARD_WIDTH - 2 * self.PADDING)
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
            lonely_colophon = len(following) == 1 and isinstance(following[0], ColophonSection)
            while len(page) > 1 and (lonely_colophon or isinstance(page[-1], HeadingSection)):
                if self._stack_height([page[-1], *following]) > limit:
                    break
                following.insert(0, page.pop())
                lonely_colophon = False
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

    async def _calculate_sections(self, result: ParseResult, content_width: int, in_repost: bool = False) -> list[SectionData]:
        document = result.document
        layout = Layout(
            content_width=content_width,
            in_repost=in_repost,
            indent=document is not None,
            major_level=min(self._heading_levels(document.blocks), default=1) if document is not None else 1,
        )
        title_lines = self._title_lines(result.title, content_width) if result.title else []
        title_height = len(title_lines) * self.fontset.title_font.line_height
        sections: list[SectionData] = []
        if in_repost:
            # 转发框里先署名后标题，与社交平台的转发样式一致
            if result.author is not None:
                sections.append(await self._byline_section(result, top_gap=0, with_time=True))
            if title_lines:
                gap = self.TITLE_GAP // 2
                sections.append(TitleSection(height=gap + title_height, lines=title_lines, top_gap=gap))
        else:
            sections.append(
                BandSection(
                    height=self._band_height(),
                    platform_name=result.platform.name,
                    label=self._band_label(result, running=False),
                    time_text=self._time_text(result),
                )
            )
            if title_lines:
                sections.append(TitleSection(height=self.TITLE_GAP + title_height, lines=title_lines, top_gap=self.TITLE_GAP))
            if result.author is not None:
                gap = self.BYLINE_GAP if title_lines else self.TITLE_GAP
                sections.append(await self._byline_section(result, top_gap=gap, with_time=False))
            sections.append(HeadRuleSection(height=self.HEAD_RULE_HEIGHT))

        if document is not None:
            for block in document.blocks:
                sections.extend(await self._block_sections(block, layout))
        else:
            media = await self._media_sections(result, layout)
            body = self._paragraph_sections(self._body_text(result), layout)
            # 视频先封面后简介，图片动态先正文后配图，图文混排保持原顺序
            media_first = not result.img_contents or any(isinstance(section, VideoCoverSection) for section in media)
            sections.extend([*media, *body] if media_first else [*body, *media])

        if result.repost:
            sections.append(await self._repost_section(result.repost, content_width))

        if not in_repost:
            sections.append(self._colophon_section(result.extra_info, content_width))
        elif result.extra_info:
            font = self.fontset.extra_font
            notes = self._wrap_text(result.extra_info, content_width, font)
            gap = self.PARAGRAPH_GAP
            sections.append(NoteSection(height=gap + len(notes) * font.line_height, lines=notes, top_gap=gap))
        return sections

    def _time_text(self, result: ParseResult) -> str | None:
        if result.timestamp is None:
            return None
        moment = datetime.fromtimestamp(result.timestamp, self.cfg.timezone)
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

    def _band_height(self) -> int:
        return self.fontset.extra_font.line_height + self.BAND_RULE_GAP + 1

    def _band_label(self, result: ParseResult, running: bool) -> str:
        """首页书眉写平台名，续页书眉写平台名和标题。字标已含平台名，不再重复"""
        logo = self.band_logos.get(result.platform.name)
        is_wordmark = logo is not None and logo.width / logo.height >= self.WORDMARK_RATIO
        name = "" if is_wordmark else result.platform.display_name
        if not running:
            return name
        title = result.title or "正文"
        return f"{name} · {title}" if name else title

    async def _byline_section(self, result: ParseResult, top_gap: int, with_time: bool) -> BylineSection:
        avatar = self._load_and_process_avatar(await result.author.get_avatar_path())
        return BylineSection(
            height=top_gap + self.AVATAR_SIZE,
            avatar=avatar,
            name=result.author.name,
            time_text=self._time_text(result) if with_time else None,
            top_gap=top_gap,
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
                    indent = layout.indent and not self.UNINDENTED.match(chunk)
                    lines = self._wrap_text(chunk, width, font, indent=indent)
                    height = top_gap + len(lines) * font.line_height
                    sections.append(ParagraphSection(height=height, lines=lines, top_gap=top_gap))
        return sections

    def _bar_heading(self, line: str, content_width: int) -> str | None:
        """▌ 起头且一行写得下的行视为小标题，返回去掉竖条后的标题文字"""
        if not line or line[0] not in self.HEADING_BARS:
            return None
        heading = line[1:].strip()
        width = content_width - self.HEADING_INDENT
        if not heading or len(self._wrap_text(heading, width, self.fontset.heading_font)) > 1:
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
        indent = self.HEADING_INDENT if major else 0
        lines = self._wrap_text(text, layout.content_width - indent, font)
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
        """序号或圆点对齐正文首行缩进，条目换行后与条目首字对齐"""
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
        title_font, url_font = self.fontset.text_font, self.fontset.extra_font
        height = self.LINK_GAP + 2 * self.LINK_PADDING + title_font.line_height + url_font.line_height
        return LinkSection(
            height=height,
            title=self._ellipsize(title, text_width, title_font),
            url=self._ellipsize(url, text_width, url_font),
            is_video=is_video,
        )

    async def _figure_section(self, content: MediaContent, caption: str | None, content_width: int) -> FigureSection | None:
        image = await self._load_figure_image(content, content_width - 2 * self.IMAGE_MAT)
        if image is None:
            return None
        font = self.fontset.extra_font
        caption_lines = self._wrap_text(caption, content_width, font) if caption else []
        height = self.FIGURE_GAP + image.height + 2 * self.IMAGE_MAT + self.FIGURE_GAP // 2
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

    async def _media_sections(self, result: ParseResult, layout: Layout) -> list[SectionData]:
        """视频画封面，单图画装裱整图，多图画宫格，图文内容逐段排"""
        width = layout.content_width
        cover = self._load_and_resize_cover(await result.cover_path, width - 2 * self.IMAGE_MAT)
        if cover is not None:
            duration = self._duration_text(result.video_contents[0].duration)
            height = self.COVER_GAP + cover.height + 2 * self.IMAGE_MAT
            return [VideoCoverSection(height=height, cover=cover, duration_text=duration)]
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

    async def _repost_section(self, repost: ParseResult, width: int) -> RepostSection:
        """转发内容按正文宽度另画一张小卡，字号与正文相同"""
        padding = self.REPOST_INNER_PADDING
        content_width = width - 2 * padding
        sections = await self._calculate_sections(repost, content_width, in_repost=True)
        image = Image.new("RGB", (width, 2 * padding + self._stack_height(sections)), self.REPOST_BG_COLOR)
        ctx = RenderContext(
            result=repost,
            image=image,
            draw=ImageDraw.Draw(image),
            left=padding,
            content_width=content_width,
            y_pos=padding,
        )
        await self._draw_sections(ctx, sections)
        return RepostSection(height=self.REPOST_GAP + image.height, card=image)

    def _colophon_section(self, info: str | None, content_width: int) -> ColophonSection:
        font = self.fontset.extra_font
        notes = self._wrap_text(info, content_width - self.SEAL_SIZE - 32, font) if info else []
        notes_height = self.NOTE_RULE_GAP + len(notes) * font.line_height if notes else 0
        return ColophonSection(height=self.COLOPHON_GAP + max(self.SEAL_SIZE, notes_height), note_lines=notes)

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
    def _load_and_process_avatar(self, avatar: Path | None) -> PILImage | None:
        """加载头像并裁成圆形，先放大再缩小以得到平滑边缘"""
        if not avatar or not avatar.exists():
            return None
        with Image.open(avatar) as original:
            avatar_img = original.convert("RGBA")
        temp_size = self.AVATAR_SIZE * self.AVATAR_UPSCALE_FACTOR
        avatar_img = avatar_img.resize((temp_size, temp_size), Image.Resampling.LANCZOS)
        mask = Image.new("L", (temp_size, temp_size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, temp_size - 1, temp_size - 1), fill=255)
        output = Image.new("RGBA", (temp_size, temp_size), (0, 0, 0, 0))
        output.paste(avatar_img, (0, 0))
        output.putalpha(mask)
        return output.resize((self.AVATAR_SIZE, self.AVATAR_SIZE), Image.Resampling.LANCZOS)

    def _create_avatar_placeholder(self) -> PILImage:
        """没有头像时画一个浅褐色的人像轮廓"""
        size = self.AVATAR_SIZE
        background = (*self.RULE_COLOR, 255)
        figure = (*self.LINK_BG_COLOR, 255)
        placeholder = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(placeholder)
        draw.ellipse((0, 0, size - 1, size - 1), fill=background)
        center_x = size // 2
        head_radius = size // 6
        head_y = int(size * 0.35)
        draw.ellipse((center_x - head_radius, head_y - head_radius, center_x + head_radius, head_y + head_radius), fill=figure)
        shoulder_y = int(size * 0.55)
        shoulder_half = int(size * 0.55) // 2
        draw.ellipse((center_x - shoulder_half, shoulder_y, center_x + shoulder_half, shoulder_y + int(size * 0.6)), fill=figure)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        placeholder.putalpha(mask)
        return placeholder

    async def _calculate_image_grid_section(self, result: ParseResult, content_width: int) -> ImageGridSection | None:
        """多图宫格，2 张和 4 张排两列，其余排三列，超过 9 张时最后一格标注剩余张数"""
        total_images = len(result.img_contents)
        img_contents = result.img_contents[: self.MAX_IMAGES_DISPLAY]
        has_more = total_images > self.MAX_IMAGES_DISPLAY
        remaining_count = total_images - self.MAX_IMAGES_DISPLAY if has_more else 0
        processed_images = []
        for img_content in img_contents:
            img = await self._load_and_process_grid_image(await img_content.get_path(), content_width, len(img_contents))
            if img is not None:
                processed_images.append(img)
        if not processed_images:
            return None
        image_count = len(processed_images)
        cols = 2 if image_count in (2, 4) else min(image_count, self.IMAGE_GRID_COLS)
        rows = (image_count + cols - 1) // cols
        row_height = max(img.height for img in processed_images)
        spacing = self.IMAGE_GRID_SPACING
        return ImageGridSection(
            height=self.GRID_GAP + spacing + rows * (row_height + spacing),
            images=processed_images,
            cols=cols,
            rows=rows,
            has_more=has_more,
            remaining_count=remaining_count,
        )

    @suppress_exception_async
    async def _load_and_process_grid_image(self, img_path: Path, content_width: int, img_count: int) -> PILImage | None:
        """裁成方形后缩放到宫格单元大小"""
        if not img_path.exists():
            return None
        with Image.open(img_path) as original:
            img = self._crop_to_square(original.convert("RGB"))
        cols = 2 if img_count in (2, 4) else self.IMAGE_GRID_COLS
        limit = self.IMAGE_2_GRID_SIZE if cols == 2 else self.IMAGE_3_GRID_SIZE
        max_size = min((content_width - self.IMAGE_GRID_SPACING * (cols + 1)) // cols, limit)
        if img.width > max_size:
            img = img.resize((max_size, max_size), Image.Resampling.LANCZOS)
        return img

    @staticmethod
    def _crop_to_square(img: PILImage) -> PILImage:
        """居中裁成方形"""
        width, height = img.size
        edge = min(width, height)
        left, top = (width - edge) // 2, (height - edge) // 2
        return img.crop((left, top, left + edge, top + edge))

    # ── 换行 ──

    def _title_lines(self, title: str, content_width: int) -> list[str]:
        """两行标题优先在括号外的标点处断开，其余情况让各行长度尽量均匀"""
        font = self.fontset.title_font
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
                if depth or current in self.CLOSING_MARKS or not at_mark:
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
            low, high = content_width // 2, content_width
            while low < high:
                middle = (low + high) // 2
                if len(self._wrap_text(title, middle, font)) <= len(lines):
                    high = middle
                else:
                    low = middle + 1
            lines = self._wrap_text(title, low, font)
        return lines

    def _wrap_text(self, text: str | None, max_width: int, font_info: FontInfo, *, indent: bool = False) -> list[str]:
        """闭合标点不起行，开引号和开括号不落行尾，英文单词、数字和网址尽量整串换行

        indent 为 True 时首行空两格。
        """
        if not text:
            return []
        if indent:
            text = "\u3000\u3000" + text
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
        """绘制文本，支持表情。行高大于字形高度时，多出的行距平分到字形上下"""
        x, y = xy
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

    @staticmethod
    def _glyph_middle(font: FontInfo) -> float:
        """行顶到汉字字面中线的距离"""
        _, top, _, bottom = font.font.getbbox("中")
        return (font.line_height - get_font_height(font.font)) // 2 + (top + bottom) / 2

    async def _page_image(self, result: ParseResult, group: list[SectionData], *, show_source: bool, show_footer: bool) -> PILImage:
        width = self.DEFAULT_CARD_WIDTH
        content_width = width - 2 * self.PADDING
        head_height = self._band_height() + self.RUNNING_HEAD_GAP if show_source else 0
        footer_height = self.FOOTER_HEIGHT if show_footer else 0
        height = 2 * self.PADDING + head_height + self._stack_height(group) + footer_height
        image = Image.new("RGB", (width, height), self.BG_COLOR)
        ctx = RenderContext(
            result=result,
            image=image,
            draw=ImageDraw.Draw(image),
            left=self.PADDING,
            content_width=content_width,
            y_pos=self.PADDING,
        )
        # 文武线，外框粗线、内框细线
        ctx.draw.rectangle((18, 18, width - 19, height - 19), outline=self.FRAME_COLOR, width=3)
        ctx.draw.rectangle((25, 25, width - 26, height - 26), outline=self.FRAME_COLOR, width=1)
        if show_source:
            await self._draw_band(ctx, self.PADDING, result.platform.name, self._band_label(result, running=True), None)
            ctx.y_pos += head_height
        await self._draw_sections(ctx, group)
        return image

    async def _draw_sections(self, ctx: RenderContext, sections: list[SectionData]) -> None:
        for section in sections:
            top = ctx.y_pos
            await self._draw_section(ctx, section, top)
            ctx.y_pos = top + section.height + self.SECTION_SPACING

    async def _draw_section(self, ctx: RenderContext, section: SectionData, top: int) -> None:
        fonts = self.fontset
        match section:
            case BandSection():
                await self._draw_band(ctx, top, section.platform_name, section.label, section.time_text)
            case TitleSection():
                await self._draw_ragged(ctx, ctx.left, top + section.top_gap, section.lines, fonts.title_font, self.TEXT_COLOR)
            case BylineSection():
                await self._draw_byline(ctx, section, top)
            case HeadRuleSection():
                rule_y = top + self.HEAD_RULE_GAP
                ctx.draw.rectangle((ctx.left, rule_y + 1, ctx.left + ctx.content_width - 1, rule_y + 1), fill=self.RULE_COLOR)
                ctx.draw.rectangle((ctx.left, rule_y, ctx.left + 55, rule_y + 2), fill=self.ACCENT_COLOR)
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
                card_x = ctx.left + (ctx.content_width - card.width) // 2
                card_y = top + self.REPOST_GAP
                ctx.image.paste(card, (card_x, card_y))
                box = (card_x, card_y, card_x + card.width - 1, card_y + card.height - 1)
                ctx.draw.rectangle(box, outline=self.REPOST_BORDER_COLOR)
            case ColophonSection():
                await self._draw_colophon(ctx, section, top)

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
        """把一行拆成两端对齐时不可拆开的单位，表情整个算一个单位。返回 (文字, 是否表情)"""
        if not contains_emoji([line]):
            return [(unit, False) for unit in self.JUSTIFY_UNITS.findall(line)]
        units: list[tuple[str, bool]] = []
        for node in parse_lines([line])[0]:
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
            widths = [emoji_width if is_emoji else font.font.getlength(unit) for unit, is_emoji in units]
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

    async def _draw_band(self, ctx: RenderContext, top: int, platform_name: str, label: str, time_text: str | None) -> None:
        """书眉，左侧平台图标和文字，右侧时间，下方一道细线"""
        font = self.fontset.extra_font
        left = ctx.left
        right = ctx.left + ctx.content_width
        logo = self.band_logos.get(platform_name)
        if logo is not None:
            ctx.image.paste(logo, (left, round(top + self._glyph_middle(font) - logo.height / 2)), logo)
            left += logo.width + 10
        if time_text:
            time_width = font.get_text_width(time_text)
            await self.text(ctx, (right - time_width, top), [time_text], font, self.EXTRA_COLOR)
            right -= time_width + 24
        if label:
            await self.text(ctx, (left, top), [self._ellipsize(label, right - left, font)], font, self.EXTRA_COLOR)
        rule_y = top + font.line_height + self.BAND_RULE_GAP
        ctx.draw.rectangle((ctx.left, rule_y, ctx.left + ctx.content_width - 1, rule_y), fill=self.RULE_COLOR)

    async def _draw_byline(self, ctx: RenderContext, section: BylineSection, top: int) -> None:
        y = top + section.top_gap
        avatar = section.avatar or self._create_avatar_placeholder()
        ctx.image.paste(avatar, (ctx.left, y), avatar)
        ctx.image.paste(self.avatar_ring, (ctx.left - 1, y - 1), self.avatar_ring)
        middle = y + self.AVATAR_SIZE / 2
        name_font = self.fontset.byline_font
        time_font = self.fontset.extra_font
        name_x = ctx.left + self.AVATAR_SIZE + 14
        available = ctx.content_width - self.AVATAR_SIZE - 14
        if section.time_text:
            available -= time_font.get_text_width(section.time_text) + 18
        name = self._ellipsize(section.name, available, name_font)
        await self.text(ctx, (name_x, round(middle - self._glyph_middle(name_font))), [name], name_font, self.TEXT_COLOR)
        if section.time_text:
            time_x = name_x + name_font.get_text_width(name) + 18
            time_y = round(middle - self._glyph_middle(time_font))
            await self.text(ctx, (time_x, time_y), [section.time_text], time_font, self.EXTRA_COLOR)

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
        """段首符号改用朱砂色。圆点与列表记号一致，其余几何符号缩小，※ 保持原大"""
        middle_y = top + self._glyph_middle(font)
        if mark in "●•":
            dot = self.list_dot
            ctx.image.paste(dot, (round(left + (font.cjk_width - dot.width) / 2), round(middle_y - dot.height / 2)), dot)
            return
        mark_font = font.font if mark == "※" else self.fontset.mark_font
        x0, y0, x1, y1 = mark_font.getbbox(mark)
        position = (round(left + font.cjk_width / 2 - (x0 + x1) / 2), round(middle_y - (y0 + y1) / 2))
        ctx.draw.text(position, mark, font=mark_font, fill=self.ACCENT_COLOR)

    async def _draw_heading(self, ctx: RenderContext, section: HeadingSection, top: int) -> None:
        y = top + section.top_gap
        if section.major:
            font = self.fontset.heading_font
            if not section.continued:
                mark = self.heading_diamond
                ctx.image.paste(mark, (ctx.left, y + round(self._glyph_middle(font) - mark.height / 2)), mark)
            await self._draw_ragged(ctx, ctx.left + self.HEADING_INDENT, y, section.lines, font, self.TEXT_COLOR)
        else:
            await self._draw_ragged(ctx, ctx.left, y, section.lines, self.fontset.subheading_font, self.TEXT_COLOR)

    async def _draw_quote(self, ctx: RenderContext, section: QuoteSection, top: int) -> None:
        """引用左侧一道浅褐竖线，文字退两格，字号略小。同一引用的各段竖线相连"""
        font = self.fontset.quote_font
        y = top + section.top_gap
        bottom = top + section.height
        rule_top = top if section.joins_previous or section.continued else y + 6
        rule_bottom = bottom + self.SECTION_SPACING if section.joins_next or section.open_end else bottom - 6
        rule_x = ctx.left + self.QUOTE_RULE_X
        ctx.draw.rectangle((rule_x, rule_top, rule_x + 2, rule_bottom), fill=self.QUOTE_RULE_COLOR)
        left = ctx.left + self.QUOTE_TEXT_X
        width = ctx.content_width - self.QUOTE_TEXT_X
        await self._draw_block(ctx, section.lines, font, left, y, width, self.QUOTE_COLOR, ragged_last=not section.open_end)

    async def _draw_list_item(self, ctx: RenderContext, section: ListItemSection, top: int) -> None:
        font = self.fontset.text_font
        y = top + section.top_gap
        marker_left = ctx.left + section.marker_x
        if section.marker and not section.continued:
            await self.text(ctx, (marker_left, y), [section.marker], font, self.TEXT_COLOR)
        elif not section.continued:
            dot = self.list_dot
            ctx.image.paste(dot, (marker_left + 4, y + round(self._glyph_middle(font) - dot.height / 2)), dot)
        left = ctx.left + section.text_x
        width = ctx.content_width - section.text_x
        await self._draw_block(ctx, section.lines, font, left, y, width, self.TEXT_COLOR, ragged_last=not section.open_end)

    def _draw_divider(self, ctx: RenderContext, top: int) -> None:
        """分隔线，两段细线夹一枚朱砂小菱形"""
        center_x = ctx.left + ctx.content_width // 2
        center_y = top + self.DIVIDER_HEIGHT // 2
        mark = self.divider_diamond
        ctx.image.paste(mark, (center_x - mark.width // 2, center_y - mark.height // 2), mark)
        for start in (center_x - 18 - 96, center_x + 18):
            ctx.draw.rectangle((start, center_y, start + 95, center_y), fill=self.RULE_COLOR)

    def _paste_framed(self, ctx: RenderContext, image: PILImage, left: int, top: int) -> None:
        """先铺装裱浅底和细边，再贴图"""
        mat = self.IMAGE_MAT
        right = left + image.width + 2 * mat - 1
        bottom = top + image.height + 2 * mat - 1
        ctx.draw.rectangle((left, top, right, bottom), fill=self.MAT_COLOR, outline=self.RULE_COLOR)
        picture = image.convert("RGBA")
        ctx.image.paste(picture, (left + mat, top + mat), picture)

    async def _draw_figure(self, ctx: RenderContext, section: FigureSection, top: int) -> None:
        y = top + self.FIGURE_GAP
        image = section.image
        left = ctx.left + (ctx.content_width - image.width - 2 * self.IMAGE_MAT) // 2
        self._paste_framed(ctx, image, left, y)
        y += image.height + 2 * self.IMAGE_MAT + self.CAPTION_GAP
        font = self.fontset.extra_font
        for line in section.caption_lines:
            line_x = ctx.left + (ctx.content_width - font.get_text_width(line)) // 2
            await self.text(ctx, (line_x, y), [line], font, self.EXTRA_COLOR)
            y += font.line_height

    def _duration_chip(self, text: str) -> PILImage:
        font = self.fontset.extra_font.font
        left, _, right, _ = font.getbbox(text)
        width, height = right - left + 18, 30
        chip = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(chip)
        draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=3, fill=(*self.TEXT_COLOR, 185))
        draw.text((width / 2, height / 2), text, font=font, fill=self.BG_COLOR, anchor="mm")
        return chip

    def _draw_video_cover(self, ctx: RenderContext, section: VideoCoverSection, top: int) -> None:
        """视频封面装裱后居中压播放键，右下角标时长"""
        cover = section.cover
        y = top + self.COVER_GAP
        left = ctx.left + (ctx.content_width - cover.width - 2 * self.IMAGE_MAT) // 2
        self._paste_framed(ctx, cover, left, y)
        image_left, image_top = left + self.IMAGE_MAT, y + self.IMAGE_MAT
        badge = self.cover_badge
        badge_x = image_left + (cover.width - badge.width) // 2
        badge_y = image_top + (cover.height - badge.height) // 2
        ctx.image.paste(badge, (badge_x, badge_y), badge)
        if section.duration_text:
            chip = self._duration_chip(section.duration_text)
            chip_x = image_left + cover.width - chip.width - 10
            chip_y = image_top + cover.height - chip.height - 10
            ctx.image.paste(chip, (chip_x, chip_y), chip)

    async def _draw_link(self, ctx: RenderContext, section: LinkSection, top: int) -> None:
        y = top + self.LINK_GAP
        bottom = top + section.height
        box = (ctx.left, y, ctx.left + ctx.content_width - 1, bottom)
        ctx.draw.rectangle(box, fill=self.LINK_BG_COLOR, outline=self.LINK_BORDER_COLOR)
        text_x = ctx.left + self.LINK_PADDING
        if section.is_video:
            badge = self.link_badge
            ctx.image.paste(badge, (text_x, y + (bottom - y - badge.height) // 2), badge)
            text_x += badge.width + self.LINK_PADDING
        text_y = y + self.LINK_PADDING
        text_y += await self.text(ctx, (text_x, text_y), [section.title], self.fontset.text_font, self.TEXT_COLOR)
        await self.text(ctx, (text_x, text_y), [section.url], self.fontset.extra_font, self.EXTRA_COLOR)

    def _draw_grid(self, ctx: RenderContext, section: ImageGridSection, top: int) -> None:
        """宫格居中排列，每张图一道细边"""
        spacing = self.IMAGE_GRID_SPACING
        limit = self.IMAGE_2_GRID_SIZE if section.cols == 2 else self.IMAGE_3_GRID_SIZE
        cell = min((ctx.content_width - spacing * (section.cols + 1)) // section.cols, limit)
        row_height = max(image.height for image in section.images)
        grid_left = ctx.left + (ctx.content_width - section.cols * cell - (section.cols - 1) * spacing) // 2
        grid_top = top + self.GRID_GAP + spacing
        for index, image in enumerate(section.images):
            row, column = divmod(index, section.cols)
            x = grid_left + column * (cell + spacing) + (cell - image.width) // 2
            y = grid_top + row * (row_height + spacing) + (row_height - image.height) // 2
            ctx.image.paste(image, (x, y))
            ctx.draw.rectangle((x - 1, y - 1, x + image.width, y + image.height), outline=self.RULE_COLOR)
            if section.has_more and index == len(section.images) - 1:
                self._draw_more_indicator(ctx.image, x, y, image.width, image.height, section.remaining_count)

    def _draw_more_indicator(self, image: PILImage, x: int, y: int, width: int, height: int, count: int) -> None:
        """宫格最后一格压暗并标注剩余张数"""
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 100))
        image.paste(overlay, (x, y), overlay)
        font = self.fontset.indicator_font.font
        ImageDraw.Draw(image).text((x + width / 2, y + height / 2), f"+{count}", fill=(255, 255, 255), font=font, anchor="mm")

    async def _draw_colophon(self, ctx: RenderContext, section: ColophonSection, top: int) -> None:
        """落款，左侧一道短线引出附注，右下角钤印"""
        y = top + self.COLOPHON_GAP
        if section.note_lines:
            ctx.draw.rectangle((ctx.left, y, ctx.left + self.NOTE_RULE_LENGTH - 1, y), fill=self.RULE_COLOR)
            font = self.fontset.extra_font
            await self.text(ctx, (ctx.left, y + self.NOTE_RULE_GAP), section.note_lines, font, self.EXTRA_COLOR)
        seal = self.seal_image
        seal_x = ctx.left + ctx.content_width - seal.width
        ctx.image.paste(seal, (seal_x, top + section.height - seal.height), seal)

    # ── 编码 ──

    async def _encode_page_under_limit(self, image: PILImage, *, index: int, count: int, max_bytes: int) -> Path:
        """逐级缩放和重编码，直到不超过字节上限。多页时在页底居中写中文页码"""
        safe_target = int(max_bytes * 0.95)
        working = image.convert("RGB")
        for scale, quality in ((1.0, 95), (0.9, 90), (0.8, 85), (0.7, 80), (0.6, 75)):
            if scale == 1.0:
                candidate = working.copy()
            else:
                size = (max(1, int(working.width * scale)), max(1, int(working.height * scale)))
                candidate = working.resize(size, Image.Resampling.LANCZOS)
            # 页码在最终编码前写入，因此页脚字节也受同一上限验收
            if count > 1:
                label = f"第{chinese_number(index)}页 · 共{chinese_number(count)}页"
                center_y = candidate.height - round((self.PADDING + self.FOOTER_HEIGHT / 2) * scale)
                ImageDraw.Draw(candidate).text(
                    (candidate.width // 2, center_y),
                    label,
                    fill=self.EXTRA_COLOR,
                    font=self.fontset.extra_font.font,
                    anchor="mm",
                )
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

