import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import lru_cache, wraps
from io import BytesIO
from pathlib import Path
from typing import ClassVar, ParamSpec, TypeVar

import aiofiles
from apilmoji import Apilmoji, EmojiCDNSource
from apilmoji.core import get_font_height
from PIL import Image, ImageChops, ImageDraw, ImageFont

from astrbot.api import logger

from .config import PluginConfig
from .data import GraphicsContent, MediaContent, ParseResult, TextContent
from .document import DividerBlock, HeadingBlock, ImageBlock, LinkInline, ParagraphBlock, block_text, iter_delivery_blocks

# 定义类型变量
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
        # bbox = self.font.getbbox(char)
        # width = int(bbox[2] - bbox[0])
        # return width
        return int(self.font.getlength(char))

    def get_char_width_fast(self, char: str) -> int:
        """快速获取单个字符宽度"""
        if "\u4e00" <= char <= "\u9fff":
            return self.cjk_width
        else:
            return self.get_char_width(char)

    def get_text_width(self, text: str) -> int:
        """计算文本宽度，使用预计算的字符宽度优化性能

        Args:
            text: 要计算宽度的文本

        Returns:
            文本宽度（像素）
        """
        if not text:
            return 0

        total_width = 0
        for char in text:
            total_width += self.get_char_width_fast(char)
        return total_width


@dataclass(eq=False, frozen=True, slots=True)
class FontSet:
    """字体集数据类"""

    _FONT_SIZES = (
        ("name", 28, 1.25),
        ("title", 34, 1.4),
        ("heading", 29, 1.45),
        ("text", 26, 1.7),
        ("extra", 22, 1.5),
        ("indicator", 60, 1.25),
    )
    """字体大小与行高倍数"""

    name_font: FontInfo
    title_font: FontInfo
    heading_font: FontInfo
    text_font: FontInfo
    extra_font: FontInfo
    indicator_font: FontInfo

    @classmethod
    def new(cls, font_data: bytes):
        font_infos: dict[str, FontInfo] = {}
        for name, size, spacing in cls._FONT_SIZES:
            font = ImageFont.truetype(BytesIO(font_data), size)
            font_infos[f"{name}_font"] = FontInfo(
                font=font,
                line_height=max(get_font_height(font), round(size * spacing)),
                cjk_width=size,
            )
        return FontSet(**font_infos)


@dataclass(eq=False, frozen=True, slots=True)
class SectionData:
    """基础部分数据类"""

    height: int


@dataclass(eq=False, frozen=True, slots=True)
class HeaderSectionData(SectionData):
    """Header 部分数据"""

    avatar: PILImage | None
    name_lines: list[str]
    time_lines: list[str]
    text_height: int


@dataclass(eq=False, frozen=True, slots=True)
class TitleSectionData(SectionData):
    """标题部分数据"""

    lines: list[str]


@dataclass(eq=False, frozen=True, slots=True)
class HeadingSectionData(SectionData):
    """正文小标题数据"""

    lines: list[str]


@dataclass(eq=False, frozen=True, slots=True)
class LinkSectionData(SectionData):
    """独占一段的链接，绘制为链接卡片"""

    title: str
    url: str
    is_video: bool


@dataclass(eq=False, frozen=True, slots=True)
class CoverSectionData(SectionData):
    """封面部分数据"""

    cover_img: PILImage


@dataclass(eq=False, frozen=True, slots=True)
class TextSectionData(SectionData):
    """文本部分数据"""

    lines: list[str]


@dataclass(eq=False, frozen=True, slots=True)
class ExtraSectionData(SectionData):
    """额外信息部分数据"""

    lines: list[str]


@dataclass(eq=False, frozen=True, slots=True)
class RepostSectionData(SectionData):
    """转发部分数据"""

    scaled_image: PILImage


@dataclass(eq=False, frozen=True, slots=True)
class ImageGridSectionData(SectionData):
    """图片网格部分数据"""

    images: list[PILImage]
    cols: int
    rows: int
    has_more: bool
    remaining_count: int


@dataclass(eq=False, frozen=True, slots=True)
class GraphicsSectionData(SectionData):
    """图文内容部分数据"""

    text_lines: list[str]
    image: PILImage
    alt_text: str | None = None


@dataclass
class RenderContext:
    """渲染上下文，存储渲染过程中的状态信息"""

    result: ParseResult
    """解析结果"""
    card_width: int
    """卡片宽度"""
    content_width: int
    """内容宽度"""
    image: PILImage
    """当前图像"""
    draw: ImageDraw.ImageDraw
    """绘图对象"""
    not_repost: bool = True
    """是否为非转发内容"""
    y_pos: int = 0
    """当前绘制位置（绘制阶段使用）"""


class Renderer:
    """统一的渲染器，将解析结果转换为消息"""

    # 卡片配置常量
    PADDING = 25
    """内边距"""
    AVATAR_SIZE = 80
    """头像大小"""
    AVATAR_TEXT_GAP = 15
    """头像和文字之间的间距"""
    MAX_COVER_WIDTH = 1000
    """封面最大宽度"""
    MAX_COVER_HEIGHT = 800
    """封面最大高度"""
    DEFAULT_CARD_WIDTH = 800
    """默认卡片宽度"""
    MIN_CARD_WIDTH = 400
    """最小卡片宽度"""
    SECTION_SPACING = 18
    """部分间距"""
    HEADING_TOP_GAP = 12
    """小标题上方额外留白"""
    HEADING_INDENT = 18
    """小标题文字相对左侧色条的缩进"""
    LINK_PADDING = 16
    """链接卡片内边距"""
    LINK_ICON_SIZE = 48
    """链接卡片播放图标直径"""
    IMAGE_RADIUS = 12
    """正文图片圆角半径"""
    FOOTER_HEIGHT = 48
    """多页卡片底部页码区高度"""
    NAME_TIME_GAP = 5
    """名称和时间之间的间距"""
    AVATAR_UPSCALE_FACTOR = 2
    """头像圆形框超采样倍数"""

    # 图片处理配置
    MIN_COVER_WIDTH = 300
    """最小封面宽度"""
    MIN_COVER_HEIGHT = 200
    """最小封面高度"""
    MAX_IMAGE_HEIGHT = 800
    """图片最大高度限制"""
    IMAGE_3_GRID_SIZE = 300
    """图片3列网格最大尺寸"""
    IMAGE_2_GRID_SIZE = 400
    """图片2列网格最大尺寸"""
    IMAGE_GRID_SPACING = 4
    """图片网格间距"""
    MAX_IMAGES_DISPLAY = 9
    """最大显示图片数量"""
    IMAGE_GRID_COLS = 3
    """图片网格列数"""

    # 转发内容配置
    REPOST_PADDING = 12
    """转发内容内边距"""
    REPOST_SCALE = 0.88
    """转发缩放比例"""

    # 颜色配置
    BG_COLOR: ClassVar[Color] = (255, 255, 255)
    """背景色"""
    TEXT_COLOR: ClassVar[Color] = (51, 51, 51)
    """文本色"""
    HEADER_COLOR: ClassVar[Color] = (0, 122, 255)
    """标题色"""
    EXTRA_COLOR: ClassVar[Color] = (136, 136, 136)
    """额外信息色"""
    ACCENT_COLOR: ClassVar[Color] = (0, 122, 255)
    """小标题色条与播放图标色"""
    LINK_BG_COLOR: ClassVar[Color] = (243, 245, 248)
    """链接卡片背景色"""
    REPOST_BG_COLOR: ClassVar[Color] = (247, 247, 247)
    """转发背景色"""
    REPOST_BORDER_COLOR: ClassVar[Color] = (230, 230, 230)
    """转发边框色"""

    # 资源名称
    _EMOJIS = "emojis"
    _RESOURCES = "resources"
    _LOGOS = "logos"
    _BUTTON_FILENAME = "media_button.png"
    _FONT_FILENAME = "HYSongYunLangHeiW-1.ttf"

    # 路径配置
    RESOURCES_DIR: ClassVar[Path] = Path(__file__).parent / _RESOURCES
    """资源目录"""
    LOGOS_DIR: ClassVar[Path] = RESOURCES_DIR / _LOGOS
    """各平台LOGO目录"""
    DEFAULT_FONT_PATH: ClassVar[Path] = RESOURCES_DIR / _FONT_FILENAME
    """默认字体路径"""
    DEFAULT_VIDEO_BUTTON_PATH: ClassVar[Path] = RESOURCES_DIR / _BUTTON_FILENAME
    """默认视频按钮路径"""

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.EMOJI_SOURCE = EmojiCDNSource(
            base_url=self.cfg.emoji_cdn,
            style=self.cfg.emoji_style,
            cache_dir=self.cfg.cache_dir / self._EMOJIS,
        )
        """Emoji Source"""

    @classmethod
    def load_resources(cls):
        """加载资源"""
        cls._load_fonts()
        cls._load_video_button()
        cls._load_platform_logos()

    @classmethod
    def _load_fonts(cls):
        """预加载自定义字体"""

        font_path = cls.DEFAULT_FONT_PATH
        # 创建 FontSet 对象
        cls.fontset = FontSet.new(font_path.read_bytes())
        logger.debug(f"加载字体「{font_path.name}」成功")

    @classmethod
    def _load_video_button(cls):
        """预加载视频按钮"""
        with Image.open(cls.DEFAULT_VIDEO_BUTTON_PATH) as img:
            cls.video_button_image: PILImage = img.convert("RGBA")

        # 设置透明度为 30%
        alpha = cls.video_button_image.split()[-1]  # 获取 alpha 通道
        alpha = alpha.point(lambda x: int(x * 0.3))  # 将透明度设置为 30%
        cls.video_button_image.putalpha(alpha)

    @classmethod
    def _load_platform_logos(cls) -> None:
        cls.platform_logos = {}
        for p in cls.LOGOS_DIR.rglob("*.png"):
            try:
                with Image.open(p) as img:
                    cls.platform_logos[p.stem] = img.convert("RGBA")
            except Exception:
                continue

    async def text(
        self,
        ctx: RenderContext,
        xy: tuple[int, int],
        lines: list[str],
        font: FontInfo,
        fill: Color,
        bold: bool = False,
    ) -> int:
        """绘制文本"""
        # 行高大于字形高度时，多出的行距平分到字形上下。
        x, y = xy
        y += (font.line_height - get_font_height(font.font)) // 2
        # 字体没有粗体字重，标题类文字错开 1 像素再画一遍加粗。
        for offset in (0, 1) if bold else (0,):
            await Apilmoji.text(
                ctx.image,
                (x + offset, y),
                lines,
                font.font,
                fill=fill,
                line_height=font.line_height,
                source=self.EMOJI_SOURCE,
            )
        return font.line_height * len(lines)

    async def _create_card_image(
        self,
        result: ParseResult,
        not_repost: bool = True,
    ) -> PILImage:
        """创建卡片图片（用于递归调用）

        Args:
            result: 解析结果
            not_repost: 是否为非转发内容，转发内容为 False

        Returns:
            PIL Image 对象
        """
        # 计算必要参数
        card_width = self.DEFAULT_CARD_WIDTH
        content_width = card_width - 2 * self.PADDING

        # 计算各部分内容的高度
        sections = await self._calculate_sections(result, content_width)

        # 计算总高度
        card_height = sum(section.height for section in sections)
        card_height += self.PADDING * 2 + self.SECTION_SPACING * (len(sections) - 1)

        # 创建画布
        bg_color = self.BG_COLOR if not_repost else self.REPOST_BG_COLOR
        image = Image.new(
            "RGB",
            (card_width, card_height),
            bg_color,
        )

        # 创建完整的渲染上下文
        ctx = RenderContext(
            result=result,
            card_width=card_width,
            content_width=content_width,
            image=image,
            draw=ImageDraw.Draw(image),
            not_repost=not_repost,
            y_pos=self.PADDING,  # 以 padding 作为起始
        )
        # 绘制各部分内容
        await self._draw_sections(ctx, sections)
        return image

    async def _card_groups(self, result: ParseResult) -> list[list[SectionData]]:
        """在分配画布前按 Section/完整文本行边界分页。"""
        card_width = self.DEFAULT_CARD_WIDTH
        content_width = card_width - 2 * self.PADDING
        sections = await self._calculate_sections(result, content_width)
        max_content_height = 12000 - self.PADDING * 2 - 128
        expanded: list[SectionData] = []
        for section in sections:
            if isinstance(section, GraphicsSectionData) and section.height > max_content_height:
                text_height = section.height - section.image.height
                available = max_content_height - text_height
                if available <= 0:
                    raise ValueError("图文块文本高度超过单页容量")
                ratio = min(1.0, available / section.image.height)
                resized = section.image.resize((max(1, int(section.image.width * ratio)), max(1, int(section.image.height * ratio))), Image.Resampling.LANCZOS)
                section = replace(section, image=resized, height=text_height + resized.height)
            if isinstance(section, (TextSectionData, TitleSectionData, ExtraSectionData)) and section.height > max_content_height:
                line_height = max(1, section.height // max(1, len(section.lines)))
                per_page = max(1, max_content_height // line_height)
                for start in range(0, len(section.lines), per_page):
                    lines = section.lines[start : start + per_page]
                    expanded.append(type(section)(height=len(lines) * line_height, lines=lines))
            else:
                expanded.append(section)

        groups: list[list[SectionData]] = []
        current: list[SectionData] = []
        height = 0
        for section in expanded:
            addition = section.height + (self.SECTION_SPACING if current else 0)
            if current and height + addition > max_content_height:
                groups.append(current)
                current = []
                height = 0
                addition = section.height
            if section.height > max_content_height:
                raise ValueError("单个图片或布局块超过卡片页最大像素高度")
            current.append(section)
            height += addition
        if current:
            groups.append(current)

        return groups

    async def _page_image(
        self, result: ParseResult, group: list[SectionData], *, show_source: bool, show_footer: bool
    ) -> PILImage:
        width = self.DEFAULT_CARD_WIDTH
        # 首页已有作者、平台图标和标题，只在续页顶部标注来源。
        lines: list[str] = []
        source_height = 0
        if show_source:
            label = f"{result.platform.display_name} · {result.title or '正文'}"
            lines = self._wrap_text(label[:120], width - 2 * self.PADDING, self.fontset.extra_font)[:2]
            source_height = len(lines) * self.fontset.extra_font.line_height + self.SECTION_SPACING
        height = sum(section.height for section in group)
        height += self.PADDING * 2 + self.SECTION_SPACING * max(0, len(group) - 1) + source_height
        if show_footer:
            height += self.FOOTER_HEIGHT
        image = Image.new("RGB", (width, height), self.BG_COLOR)
        ctx = RenderContext(result=result, card_width=width, content_width=width - 2 * self.PADDING,
                            image=image, draw=ImageDraw.Draw(image), y_pos=self.PADDING)
        await self.text(ctx, (self.PADDING, self.PADDING), lines, self.fontset.extra_font, self.EXTRA_COLOR)
        ctx.y_pos += source_height
        await self._draw_sections(ctx, group)
        return image

    @staticmethod
    def _split_page_group(group: list[SectionData]) -> tuple[list[SectionData], list[SectionData]] | None:
        if len(group) > 1:
            middle = len(group) // 2
            return group[:middle], group[middle:]
        section = group[0]
        if isinstance(section, (TextSectionData, TitleSectionData, ExtraSectionData)) and len(section.lines) > 1:
            middle = len(section.lines) // 2
            line_height = max(1, section.height // len(section.lines))
            return ([replace(section, lines=section.lines[:middle], height=middle * line_height)],
                    [replace(section, lines=section.lines[middle:], height=(len(section.lines) - middle) * line_height)])
        return None

    async def render_card(
        self, result: ParseResult, *, max_bytes: int | None = None
    ) -> list[Path]:
        """渲染有序卡片页，并对每个编码文件执行真实字节验收。"""
        max_bytes = max_bytes or self.cfg.rendered_image_max_bytes
        groups = await self._card_groups(result)
        while groups:
            pages: list[Path] = []
            completed = False
            try:
                for index, group in enumerate(groups):
                    band = await self._page_image(
                        result, group, show_source=index > 0, show_footer=len(groups) > 1
                    )
                    try:
                        pages.append(await self._encode_page_under_limit(band, index=index + 1, count=len(groups), max_bytes=max_bytes))
                    except ValueError:
                        split = self._split_page_group(group)
                        if split is None or len(groups) >= 1000:
                            raise
                        groups[index:index + 1] = list(split)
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

        包括文章正文图片和图文内容的图片，以及转发内容里的这两类图片。
        网格里的方形缩略图和视频封面不算，它们没有完整显示原图。
        """
        if result.document is not None:
            images: list[MediaContent] = [
                block.source
                for block in iter_delivery_blocks(result.document.blocks)
                if isinstance(block, ImageBlock)
            ]
        elif result.video_contents or result.img_contents:
            images = []
        else:
            images = list(result.graphics_contents)
        if result.repost:
            images.extend(self.card_images(result.repost))
        return images

    async def _encode_page_under_limit(
        self, image: PILImage, *, index: int, count: int, max_bytes: int
    ) -> Path:
        safe_target = int(max_bytes * 0.95)
        working = image.convert("RGB")
        for scale, quality in ((1.0, 95), (0.9, 90), (0.8, 85), (0.7, 80), (0.6, 75)):
            if scale == 1.0:
                candidate = working.copy()
            else:
                candidate = working.resize(
                    (max(1, int(working.width * scale)), max(1, int(working.height * scale))),
                    Image.Resampling.LANCZOS,
                )
            # 页码在最终编码前写入，因此页脚字节也受同一上限验收。只有一页时不写页码。
            if count > 1:
                draw = ImageDraw.Draw(candidate)
                footer = f"第 {index}/{count} 页"
                draw.text((candidate.width - 150, candidate.height - 36), footer, fill=self.EXTRA_COLOR, font=self.fontset.extra_font.font)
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

    @suppress_exception
    def _load_and_resize_cover(
        self,
        cover_path: Path | None,
        content_width: int,
    ) -> PILImage | None:
        """加载并调整封面尺寸

        Args:
            cover_path: 封面路径
            content_width: 内容区域宽度, 封面会缩放到此宽度以确保左右padding一致
        """
        if not cover_path or not cover_path.exists():
            return None

        with Image.open(cover_path) as original_img:
            # 转换为 RGB 模式以确保兼容性
            if original_img.mode not in ("RGB", "RGBA"):
                cover_img = original_img.convert("RGB")
            else:
                cover_img = original_img

            # 封面宽度应该等于内容区域宽度，以确保左右padding一致
            target_width = content_width

            # 计算缩放比例（保持宽高比）
            if cover_img.width != target_width:
                scale_ratio = target_width / cover_img.width
                new_width = target_width
                new_height = int(cover_img.height * scale_ratio)

                # 检查高度是否超过最大限制
                if new_height > self.MAX_COVER_HEIGHT:
                    # 如果高度超限，按高度重新计算
                    scale_ratio = self.MAX_COVER_HEIGHT / new_height
                    new_height = self.MAX_COVER_HEIGHT
                    new_width = int(new_width * scale_ratio)

                cover_img = cover_img.resize(
                    (new_width, new_height),
                    Image.Resampling.LANCZOS,
                )
            elif cover_img is original_img:
                # 如果没有做任何转换，需要 copy 一份，因为原图会在 with 结束时关闭
                cover_img = cover_img.copy()

            return cover_img

    @suppress_exception
    def _load_and_process_avatar(self, avatar: Path | None) -> PILImage | None:
        """加载并处理头像（圆形裁剪，带抗锯齿）"""
        if not avatar or not avatar.exists():
            return None

        with Image.open(avatar) as original_img:
            # 转换为 RGBA 模式（用于更好的抗锯齿效果）
            if original_img.mode != "RGBA":
                avatar_img = original_img.convert("RGBA")
            else:
                avatar_img = original_img

            # 使用超采样技术提高质量：先放大到指定倍数
            scale = self.AVATAR_UPSCALE_FACTOR
            temp_size = self.AVATAR_SIZE * scale
            avatar_img = avatar_img.resize(
                (temp_size, temp_size),
                Image.Resampling.LANCZOS,
            )

            # 创建高分辨率圆形遮罩（带抗锯齿）
            mask = Image.new("L", (temp_size, temp_size), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.ellipse((0, 0, temp_size - 1, temp_size - 1), fill=255)

            # 应用遮罩
            output_avatar = Image.new(
                "RGBA",
                (temp_size, temp_size),
                (0, 0, 0, 0),
            )
            output_avatar.paste(avatar_img, (0, 0))
            output_avatar.putalpha(mask)

            # 缩小到目标尺寸（抗锯齿缩放）
            output_avatar = output_avatar.resize(
                (self.AVATAR_SIZE, self.AVATAR_SIZE),
                Image.Resampling.LANCZOS,
            )

            return output_avatar

    async def _calculate_sections(
        self, result: ParseResult, content_width: int
    ) -> list[SectionData]:
        """计算各部分内容的高度和数据"""
        sections: list[SectionData] = []

        # 1. Header 部分
        header_section = await self._calculate_header_section(result, content_width)
        if header_section is not None:
            sections.append(header_section)

        # 2. 标题部分
        if result.title:
            title_lines = self._wrap_text(
                result.title,
                content_width,
                self.fontset.title_font,
            )
            title_height = len(title_lines) * self.fontset.title_font.line_height
            sections.append(TitleSectionData(height=title_height, lines=title_lines))

        # 3. 结构化文章：按同一块序列生成卡片，和全文发送保持一致。
        if result.document is not None:
            for block in iter_delivery_blocks(result.document.blocks):
                if isinstance(block, ImageBlock):
                    graphics = GraphicsContent(
                        block.source.path_task,
                        None,
                        block.caption or block.alt,
                    )
                    section = await self._calculate_graphics_section(
                        graphics, content_width
                    )
                    if section:
                        sections.append(section)
                    else:
                        raise ValueError("正文图片无法渲染，已中止完整卡片输出")
                    continue
                text = "────────" if isinstance(block, DividerBlock) else block_text(block).strip()
                if not text:
                    continue
                if isinstance(block, HeadingBlock):
                    font = self.fontset.heading_font
                    lines = self._wrap_text(text, content_width - self.HEADING_INDENT, font)
                    sections.append(
                        HeadingSectionData(height=self.HEADING_TOP_GAP + len(lines) * font.line_height, lines=lines)
                    )
                    continue
                # 整段只有一个链接时画成链接卡片，例如正文里嵌入的视频。
                if (
                    isinstance(block, ParagraphBlock)
                    and len(block.inlines) == 1
                    and isinstance(block.inlines[0], LinkInline)
                    and block.inlines[0].safe_url
                ):
                    link = block.inlines[0]
                    sections.append(self._calculate_link_section(link.display_text, link.safe_url, content_width))
                    continue
                # 块内的空行分段各自成节，长文才能在段落之间分页。
                for paragraph in text.split("\n\n"):
                    lines = self._wrap_text(paragraph.strip(), content_width, self.fontset.text_font)
                    if lines:
                        sections.append(
                            TextSectionData(height=len(lines) * self.fontset.text_font.line_height, lines=lines)
                        )

        # 4. 普通媒体摘要
        elif cover_img := self._load_and_resize_cover(
            await result.cover_path,
            content_width=content_width,
        ):
            sections.append(
                CoverSectionData(height=cover_img.height, cover_img=cover_img)
            )
        elif result.img_contents:
            # 如果没有封面但有图片，处理图片列表
            img_grid_section = await self._calculate_image_grid_section(
                result,
                content_width,
            )
            if img_grid_section:
                sections.append(img_grid_section)
        elif result.graphics_contents:
            for graphics_content in result.graphics_contents:
                graphics_section = await self._calculate_graphics_section(
                    graphics_content,
                    content_width,
                )
                if graphics_section:
                    sections.append(graphics_section)

        # 5. 文本内容（结构化文章已包含在块序列中）
        if result.document is None:
            body_parts = [result.text] if result.text else []
            seen = set()
            candidates = list(result.contents)
            for group in result.send_groups:
                candidates.extend(group.contents)
            for content in candidates:
                if isinstance(content, TextContent) and id(content) not in seen:
                    seen.add(id(content))
                    if content.text and content.text != result.text:
                        body_parts.append(content.text)
            # 按空行分段，段间用节间距代替整行空白，行距放大后段落不会隔得太开。
            for paragraph in re.split(r"\n\s*\n", "\n\n".join(body_parts)):
                text_lines = self._wrap_text(paragraph.strip(), content_width, self.fontset.text_font)
                if text_lines:
                    text_height = len(text_lines) * self.fontset.text_font.line_height
                    sections.append(TextSectionData(height=text_height, lines=text_lines))

        # 6. 额外信息
        if result.extra_info:
            extra_lines = self._wrap_text(
                result.extra_info,
                content_width,
                self.fontset.extra_font,
            )
            extra_height = len(extra_lines) * self.fontset.extra_font.line_height
            sections.append(ExtraSectionData(height=extra_height, lines=extra_lines))

        # 7. 转发内容
        if result.repost:
            repost_section = await self._calculate_repost_section(result.repost)
            sections.append(repost_section)

        return sections

    def _calculate_link_section(self, title: str, url: str, content_width: int) -> LinkSectionData:
        """链接卡片固定两行，标题和网址超长时截断。"""
        is_video = "/video/" in url or "youtube.com/watch" in url or "youtu.be/" in url
        text_width = content_width - 2 * self.LINK_PADDING
        if is_video:
            text_width -= self.LINK_ICON_SIZE + self.LINK_PADDING
        title_lines = self._wrap_text(title, text_width, self.fontset.text_font)
        url_lines = self._wrap_text(url, text_width, self.fontset.extra_font)
        height = 2 * self.LINK_PADDING + self.fontset.text_font.line_height + self.fontset.extra_font.line_height
        return LinkSectionData(
            height=height,
            title=title_lines[0] + ("…" if len(title_lines) > 1 else ""),
            url=url_lines[0] + ("…" if len(url_lines) > 1 else ""),
            is_video=is_video,
        )

    @suppress_exception_async
    async def _calculate_graphics_section(
        self, graphics_content: GraphicsContent, content_width: int
    ) -> GraphicsSectionData | None:
        """计算图文内容部分的高度和内容"""
        # 加载图片
        img_path = await graphics_content.get_path()
        with Image.open(img_path) as original_img:
            # 调整图片尺寸以适应内容宽度
            if original_img.width > content_width:
                ratio = content_width / original_img.width
                new_height = int(original_img.height * ratio)
                image = original_img.resize(
                    (content_width, new_height),
                    Image.Resampling.LANCZOS,
                )
            else:
                # 如果不需要缩放，copy 一份
                image = original_img.copy()

            # 处理文本内容
            text_lines = []
            if graphics_content.text:
                text_lines = self._wrap_text(
                    graphics_content.text,
                    content_width,
                    self.fontset.text_font,
                )

            # 计算总高度：文本高度 + 图片高度 + alt文本高度 + 间距
            text_height = (
                len(text_lines) * self.fontset.text_font.line_height
                if text_lines
                else 0
            )
            alt_height = (
                self.fontset.extra_font.line_height if graphics_content.alt else 0
            )
            total_height = text_height + image.height + alt_height
            if text_lines:
                total_height += self.SECTION_SPACING  # 文本和图片之间的间距
            if graphics_content.alt:
                total_height += self.SECTION_SPACING  # 图片和alt文本之间的间距

            return GraphicsSectionData(
                height=total_height,
                text_lines=text_lines,
                image=image,
                alt_text=graphics_content.alt,
            )

    async def _calculate_header_section(
        self,
        result: ParseResult,
        content_width: int,
    ) -> HeaderSectionData | None:
        """计算 header 部分的高度和内容"""
        if result.author is None:
            return None

        # 加载头像
        avatar_img = self._load_and_process_avatar(
            await result.author.get_avatar_path()
        )

        # 计算文字区域宽度（始终预留头像空间）
        text_area_width = content_width - (self.AVATAR_SIZE + self.AVATAR_TEXT_GAP)

        # 发布者名称
        name_lines = self._wrap_text(
            result.author.name,
            text_area_width,
            self.fontset.name_font,
        )

        # 时间
        time_text = result.formatted_datetime()
        time_lines = self._wrap_text(
            time_text,
            text_area_width,
            self.fontset.extra_font,
        )

        # 计算 header 高度（取头像和文字中较大者）
        text_height = len(name_lines) * self.fontset.name_font.line_height
        if time_lines:
            text_height += (
                self.NAME_TIME_GAP
                + len(time_lines) * self.fontset.extra_font.line_height
            )
        header_height = max(self.AVATAR_SIZE, text_height)

        return HeaderSectionData(
            height=header_height,
            avatar=avatar_img,
            name_lines=name_lines,
            time_lines=time_lines,
            text_height=text_height,
        )

    async def _calculate_repost_section(self, repost: ParseResult) -> RepostSectionData:
        """计算转发内容的高度和内容（递归调用绘制方法）"""
        repost_image = await self._create_card_image(repost, False)
        # 缩放图片
        scaled_width = int(repost_image.width * self.REPOST_SCALE)
        scaled_height = int(repost_image.height * self.REPOST_SCALE)
        repost_image_scaled = repost_image.resize(
            (scaled_width, scaled_height),
            Image.Resampling.LANCZOS,
        )

        return RepostSectionData(
            height=scaled_height + self.REPOST_PADDING * 2,  # 加上转发容器的内边距
            scaled_image=repost_image_scaled,
        )

    async def _calculate_image_grid_section(
        self, result: ParseResult, content_width: int
    ) -> ImageGridSectionData | None:
        """计算图片网格部分的高度和内容"""
        if not result.img_contents:
            return None

        # 检查是否有超过最大显示数量的图片
        total_images = len(result.img_contents)
        has_more = total_images > self.MAX_IMAGES_DISPLAY

        # 如果超过最大显示数量，处理前N张，最后一张显示+N效果
        if has_more:
            img_contents = result.img_contents[: self.MAX_IMAGES_DISPLAY]
            remaining_count = total_images - self.MAX_IMAGES_DISPLAY
        else:
            img_contents = result.img_contents[: self.MAX_IMAGES_DISPLAY]
            remaining_count = 0

        processed_images = []
        img_count = len(img_contents)

        for img_content in img_contents:
            img_path = await img_content.get_path()
            # 使用装饰器保护的方法，失败会返回 None
            img = await self._load_and_process_grid_image(
                img_path, content_width, img_count
            )
            if img is not None:
                processed_images.append(img)

        if not processed_images:
            return None

        # 计算网格布局
        image_count = len(processed_images)

        if image_count == 1:
            # 单张图片
            cols, rows = 1, 1
        elif image_count in (2, 4):
            # 2张或4张图片，使用2列布局
            cols, rows = 2, (image_count + 1) // 2
        else:
            # 多张图片，使用3列布局（九宫格）
            cols = self.IMAGE_GRID_COLS
            rows = (image_count + cols - 1) // cols

        # 计算高度
        max_img_height = max(img.height for img in processed_images)
        if len(processed_images) == 1:
            # 单张图片
            grid_height = max_img_height
        else:
            # 多张图片：上间距 + (图片 + 间距) * 行数
            grid_height = self.IMAGE_GRID_SPACING + rows * (
                max_img_height + self.IMAGE_GRID_SPACING
            )

        return ImageGridSectionData(
            height=grid_height,
            images=processed_images,
            cols=cols,
            rows=rows,
            has_more=has_more,
            remaining_count=remaining_count,
        )

    @suppress_exception_async
    async def _load_and_process_grid_image(
        self,
        img_path: Path,
        content_width: int,
        img_count: int,
    ) -> PILImage | None:
        """加载并处理网格图片

        Args:
            img_path: 图片路径
            content_width: 内容宽度
            img_count: 图片总数（用于决定处理方式）

        Returns:
            处理后的图片对象，失败返回 None
        """
        if not img_path.exists():
            return None

        with Image.open(img_path) as original_img:
            img = original_img

            # 根据图片数量决定处理方式
            if img_count >= 2:
                # 2张及以上图片，统一为方形
                img = self._crop_to_square(img)

            # 计算图片尺寸
            if img_count == 1:
                # 单张图片，根据卡片宽度调整，与视频封面保持一致
                max_width = content_width
                max_height = min(self.MAX_IMAGE_HEIGHT, content_width)  # 限制最大高度
                if img.width > max_width or img.height > max_height:
                    ratio = min(max_width / img.width, max_height / img.height)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size, Image.Resampling.LANCZOS)
                elif img is original_img:
                    # 如果没有做任何转换，需要 copy 一份
                    img = img.copy()
            else:
                # 多张图片，计算最大尺寸
                if img_count in (2, 4):
                    # 2张或4张图片，使用2列布局
                    num_gaps = 3  # 2列有3个间距
                    max_size = (content_width - self.IMAGE_GRID_SPACING * num_gaps) // 2
                    max_size = min(max_size, self.IMAGE_2_GRID_SIZE)
                else:
                    # 多张图片，使用3列布局
                    num_gaps = self.IMAGE_GRID_COLS + 1
                    max_size = (
                        content_width - self.IMAGE_GRID_SPACING * num_gaps
                    ) // self.IMAGE_GRID_COLS
                    max_size = min(max_size, self.IMAGE_3_GRID_SIZE)

                # 调整多张图片的尺寸
                if img.width > max_size or img.height > max_size:
                    ratio = min(max_size / img.width, max_size / img.height)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size, Image.Resampling.LANCZOS)
                elif img is original_img:
                    # 如果没有做任何转换，需要 copy 一份
                    img = img.copy()

            return img

    def _crop_to_square(self, img: PILImage) -> PILImage:
        """将图片裁剪为方形（上下切割）"""
        width, height = img.size

        if width == height:
            return img

        if width > height:
            # 宽图片，左右切割
            left = (width - height) // 2
            right = left + height
            return img.crop((left, 0, right, height))
        else:
            # 高图片，上下切割
            top = (height - width) // 2
            bottom = top + width
            return img.crop((0, top, width, bottom))

    async def _draw_sections(
        self, ctx: RenderContext, sections: list[SectionData]
    ) -> None:
        """绘制所有内容到画布上"""
        for section in sections:
            match section:
                case HeaderSectionData() as header:
                    await self._draw_header(ctx, header)
                case TitleSectionData() as title:
                    await self._draw_title(ctx, title.lines)
                case HeadingSectionData() as heading:
                    await self._draw_heading(ctx, heading.lines)
                case LinkSectionData() as link:
                    await self._draw_link(ctx, link)
                case CoverSectionData() as cover:
                    self._draw_cover(ctx, cover.cover_img)
                case TextSectionData() as text:
                    await self._draw_text(ctx, text.lines)
                case GraphicsSectionData() as graphics:
                    await self._draw_graphics(ctx, graphics)
                case ExtraSectionData() as extra:
                    await self._draw_extra(ctx, extra.lines)
                case RepostSectionData() as repost:
                    self._draw_repost(ctx, repost)
                case ImageGridSectionData() as image_grid:
                    self._draw_image_grid(ctx, image_grid)

    def _create_avatar_placeholder(self) -> PILImage:
        """创建默认头像占位符"""
        # 头像占位符配置常量
        placeholder_bg_color = (230, 230, 230, 255)
        placeholder_fg_color = (200, 200, 200, 255)
        head_ratio = 0.35  # 头部位置比例
        head_radius_ratio = 1 / 6  # 头部半径比例
        shoulder_y_ratio = 0.55  # 肩部 Y 位置比例
        shoulder_width_ratio = 0.55  # 肩部宽度比例
        shoulder_height_ratio = 0.6  # 肩部高度比例

        placeholder = Image.new(
            "RGBA",
            (self.AVATAR_SIZE, self.AVATAR_SIZE),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(placeholder)

        # 绘制圆形背景
        draw.ellipse(
            (0, 0, self.AVATAR_SIZE - 1, self.AVATAR_SIZE - 1),
            fill=placeholder_bg_color,
        )

        # 绘制简单的用户图标（圆形头部 + 肩部）
        center_x = self.AVATAR_SIZE // 2

        # 头部圆形
        head_radius = int(self.AVATAR_SIZE * head_radius_ratio)
        head_y = int(self.AVATAR_SIZE * head_ratio)
        draw.ellipse(
            (
                center_x - head_radius,
                head_y - head_radius,
                center_x + head_radius,
                head_y + head_radius,
            ),
            fill=placeholder_fg_color,
        )

        # 肩部
        shoulder_y = int(self.AVATAR_SIZE * shoulder_y_ratio)
        shoulder_width = int(self.AVATAR_SIZE * shoulder_width_ratio)
        shoulder_height = int(self.AVATAR_SIZE * shoulder_height_ratio)
        draw.ellipse(
            (
                center_x - shoulder_width // 2,
                shoulder_y,
                center_x + shoulder_width // 2,
                shoulder_y + shoulder_height,
            ),
            fill=placeholder_fg_color,
        )

        # 创建圆形遮罩确保不超出边界
        mask = Image.new("L", (self.AVATAR_SIZE, self.AVATAR_SIZE), 0)
        mask_draw = ImageDraw.Draw(mask)
        mask_draw.ellipse((0, 0, self.AVATAR_SIZE - 1, self.AVATAR_SIZE - 1), fill=255)

        # 应用遮罩
        placeholder.putalpha(mask)
        return placeholder

    async def _draw_header(
        self, ctx: RenderContext, section: HeaderSectionData
    ) -> None:
        """绘制 header 部分"""
        x_pos = self.PADDING

        # 绘制头像或占位符
        avatar = section.avatar if section.avatar else self._create_avatar_placeholder()
        ctx.image.paste(avatar, (x_pos, ctx.y_pos), avatar)

        # 文字始终从头像位置后面开始
        text_x = self.PADDING + self.AVATAR_SIZE + self.AVATAR_TEXT_GAP

        # 计算文字垂直居中位置（对齐头像中轴）
        avatar_center = ctx.y_pos + self.AVATAR_SIZE // 2
        text_start_y = avatar_center - section.text_height // 2
        text_y = text_start_y

        # 发布者名称（蓝色）
        text_y += await self.text(
            ctx,
            (text_x, text_y),
            section.name_lines,
            self.fontset.name_font,
            fill=self.HEADER_COLOR,
        )

        # 时间（灰色）
        if section.time_lines:
            text_y += self.NAME_TIME_GAP
            text_y += await self.text(
                ctx,
                (text_x, text_y),
                section.time_lines,
                self.fontset.extra_font,
                fill=self.EXTRA_COLOR,
            )

        # 在右侧绘制平台 logo（仅在非转发内容时绘制）
        if ctx.not_repost:
            platform_name = ctx.result.platform.name
            if platform_name in self.platform_logos:
                logo_img = self.platform_logos[platform_name]
                # 计算 logo 位置（右侧对齐）
                logo_x = ctx.image.width - self.PADDING - logo_img.width
                # 垂直居中对齐头像
                logo_y = ctx.y_pos + (self.AVATAR_SIZE - logo_img.height) // 2
                ctx.image.paste(logo_img, (logo_x, logo_y), logo_img)

        ctx.y_pos += section.height + self.SECTION_SPACING

    async def _draw_title(self, ctx: RenderContext, lines: list[str]) -> None:
        """绘制标题"""
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.title_font,
            self.TEXT_COLOR,
            bold=True,
        )

        ctx.y_pos += self.SECTION_SPACING

    async def _draw_heading(self, ctx: RenderContext, lines: list[str]) -> None:
        """绘制正文小标题：左侧色条加粗体文字"""
        font = self.fontset.heading_font
        ctx.y_pos += self.HEADING_TOP_GAP
        text_height = len(lines) * font.line_height
        ctx.draw.rounded_rectangle(
            (self.PADDING, ctx.y_pos + 8, self.PADDING + 5, ctx.y_pos + text_height - 8),
            radius=3,
            fill=self.ACCENT_COLOR,
        )
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING + self.HEADING_INDENT, ctx.y_pos),
            lines,
            font,
            self.TEXT_COLOR,
            bold=True,
        )
        ctx.y_pos += self.SECTION_SPACING

    async def _draw_link(self, ctx: RenderContext, section: LinkSectionData) -> None:
        """绘制链接卡片，视频链接带播放图标"""
        top = ctx.y_pos
        ctx.draw.rounded_rectangle(
            (self.PADDING, top, self.PADDING + ctx.content_width, top + section.height),
            radius=14,
            fill=self.LINK_BG_COLOR,
        )
        text_x = self.PADDING + self.LINK_PADDING
        if section.is_video:
            size = self.LINK_ICON_SIZE
            icon_x = text_x
            icon_y = top + (section.height - size) // 2
            ctx.draw.ellipse((icon_x, icon_y, icon_x + size, icon_y + size), fill=self.ACCENT_COLOR)
            ctx.draw.polygon(
                [
                    (icon_x + size * 0.40, icon_y + size * 0.28),
                    (icon_x + size * 0.40, icon_y + size * 0.72),
                    (icon_x + size * 0.74, icon_y + size * 0.50),
                ],
                fill=(255, 255, 255),
            )
            text_x += size + self.LINK_PADDING
        text_y = top + self.LINK_PADDING
        text_y += await self.text(ctx, (text_x, text_y), [section.title], self.fontset.text_font, self.TEXT_COLOR)
        await self.text(ctx, (text_x, text_y), [section.url], self.fontset.extra_font, self.EXTRA_COLOR)
        ctx.y_pos += section.height + self.SECTION_SPACING

    def _draw_cover(self, ctx: RenderContext, cover_img: PILImage) -> None:
        """绘制封面"""
        # 封面从左边padding开始，和文字、头像对齐
        x_pos = self.PADDING
        ctx.image.paste(cover_img, (x_pos, ctx.y_pos))

        # 添加视频播放按钮（居中）
        button_size = 128  # 固定使用 128x128 尺寸
        button_x = x_pos + (cover_img.width - button_size) // 2
        button_y = ctx.y_pos + (cover_img.height - button_size) // 2
        ctx.image.paste(
            self.video_button_image,
            (button_x, button_y),
            self.video_button_image,
        )

        ctx.y_pos += cover_img.height + self.SECTION_SPACING

    async def _draw_text(self, ctx: RenderContext, lines: list[str]) -> None:
        """绘制文本内容"""
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.text_font,
            fill=self.TEXT_COLOR,
        )
        ctx.y_pos += self.SECTION_SPACING

    async def _draw_graphics(
        self, ctx: RenderContext, section: GraphicsSectionData
    ) -> None:
        """绘制图文内容"""
        # 绘制文本内容（如果有）
        if section.text_lines:
            ctx.y_pos += await self.text(
                ctx,
                (self.PADDING, ctx.y_pos),
                section.text_lines,
                self.fontset.text_font,
                fill=self.TEXT_COLOR,
            )
            ctx.y_pos += self.SECTION_SPACING  # 文本和图片之间的间距

        # 绘制图片（居中）
        x_pos = self.PADDING + (ctx.content_width - section.image.width) // 2
        # 圆角遮罩；透明图片同时保留原有透明区域。小图按尺寸缩小圆角。
        image = section.image.convert("RGBA")
        radius = min(self.IMAGE_RADIUS, image.width // 8, image.height // 8)
        mask = Image.new("L", image.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius=radius, fill=255)
        ctx.image.paste(image, (x_pos, ctx.y_pos), ImageChops.multiply(mask, image.getchannel("A")))
        ctx.y_pos += section.image.height

        # 绘制 alt 文本（如果有，居中显示）
        if section.alt_text:
            ctx.y_pos += self.SECTION_SPACING  # 图片和alt文本之间的间距
            # 计算文本居中位置
            extra_font_info = self.fontset.extra_font
            text_width = extra_font_info.get_text_width(section.alt_text)
            text_x = self.PADDING + (ctx.content_width - text_width) // 2
            ctx.y_pos += await self.text(
                ctx,
                (text_x, ctx.y_pos),
                [section.alt_text],
                self.fontset.extra_font,
                fill=self.EXTRA_COLOR,
            )

        ctx.y_pos += self.SECTION_SPACING

    async def _draw_extra(self, ctx: RenderContext, lines: list[str]) -> None:
        """绘制额外信息"""
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.extra_font,
            fill=self.EXTRA_COLOR,
        )

    def _draw_repost(self, ctx: RenderContext, section: RepostSectionData) -> None:
        """绘制转发内容"""
        # 获取缩放后的转发图片
        repost_image = section.scaled_image

        # 转发框占满整个内容区域，左右和边缘对齐
        repost_x = self.PADDING
        repost_y = ctx.y_pos
        repost_width = ctx.content_width  # 转发框宽度等于内容区域宽度
        repost_height = section.height

        # 绘制转发背景（圆角矩形）
        self._draw_rounded_rectangle(
            ctx.image,
            (repost_x, repost_y, repost_x + repost_width, repost_y + repost_height),
            self.REPOST_BG_COLOR,
            radius=8,
        )

        # 绘制转发边框
        self._draw_rounded_rectangle_border(
            ctx.draw,
            (repost_x, repost_y, repost_x + repost_width, repost_y + repost_height),
            self.REPOST_BORDER_COLOR,
            radius=8,
            width=1,
        )

        # 转发图片在转发容器中居中
        card_x = repost_x + (repost_width - repost_image.width) // 2
        card_y = repost_y + self.REPOST_PADDING

        # 将缩放后的转发图片贴到主画布上
        ctx.image.paste(repost_image, (card_x, card_y))

        ctx.y_pos += repost_height + self.SECTION_SPACING

    def _draw_image_grid(
        self, ctx: RenderContext, section: ImageGridSectionData
    ) -> None:
        """绘制图片网格"""
        images = section.images
        cols = section.cols
        rows = section.rows
        has_more = section.has_more
        remaining_count = section.remaining_count

        if not images:
            return

        # 计算每个图片的尺寸和间距
        available_width = ctx.content_width  # 可用宽度
        img_spacing = self.IMAGE_GRID_SPACING

        # 根据图片数量计算每个图片的尺寸
        if len(images) == 1:
            # 单张图片，使用完整的可用宽度，与视频封面保持一致
            max_img_size = available_width
        else:
            # 多张图片，统一使用间距计算，确保所有间距相同
            num_gaps = cols + 1  # 2列有3个间距，3列有4个间距
            calculated_size = (available_width - img_spacing * num_gaps) // cols
            max_img_size = (
                self.IMAGE_2_GRID_SIZE if cols == 2 else self.IMAGE_3_GRID_SIZE
            )
            max_img_size = min(calculated_size, max_img_size)

        current_y = ctx.y_pos

        for row in range(rows):
            row_start = row * cols
            row_end = min(row_start + cols, len(images))
            row_images = images[row_start:row_end]

            # 计算这一行的最大高度
            max_height = max(img.height for img in row_images)

            # 绘制这一行的图片
            for i, img in enumerate(row_images):
                # 统一使用间距计算方式
                img_x = self.PADDING + img_spacing + i * (max_img_size + img_spacing)

                img_y = current_y + img_spacing  # 每行上方都有间距

                # 居中放置图片
                y_offset = (max_height - img.height) // 2
                ctx.image.paste(img, (img_x, img_y + y_offset))

                # 如果是最后一张图片且有更多图片，绘制+N效果
                if (
                    has_more
                    and row == rows - 1
                    and i == len(row_images) - 1
                    and len(images) == self.MAX_IMAGES_DISPLAY
                ):
                    self._draw_more_indicator(
                        ctx.image,
                        img_x,
                        img_y,
                        max_img_size,
                        max_height,
                        remaining_count,
                    )

            current_y += img_spacing + max_height

        ctx.y_pos = current_y + img_spacing + self.SECTION_SPACING

    def _draw_more_indicator(
        self,
        image: PILImage,
        img_x: int,
        img_y: int,
        img_width: int,
        img_height: int,
        count: int,
    ):
        """在图片上绘制+N指示器"""
        draw = ImageDraw.Draw(image)

        # 创建半透明黑色遮罩（透明度 1/4）
        overlay = Image.new("RGBA", (img_width, img_height), (0, 0, 0, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        overlay_draw.rectangle(
            (0, 0, img_width - 1, img_height - 1), fill=(0, 0, 0, 100)
        )

        # 将遮罩贴到图片上
        image.paste(overlay, (img_x, img_y), overlay)

        # 绘制+N文字
        text = f"+{count}"
        font_info = self.fontset.indicator_font
        # 计算文字位置（居中）
        text_width = font_info.get_text_width(text)
        text_x = img_x + (img_width - text_width) // 2
        text_y = img_y + (img_height - font_info.line_height) // 2

        # 绘制50%透明白色文字
        draw.text((text_x, text_y), text, fill=(255, 255, 255), font=font_info.font)

    def _draw_rounded_rectangle(
        self,
        image: PILImage,
        bbox: tuple[int, int, int, int],
        fill_color: Color,
        radius: int = 8,
    ):
        """绘制圆角矩形"""
        x1, y1, x2, y2 = bbox
        draw = ImageDraw.Draw(image)

        # 绘制主体矩形
        draw.rectangle((x1 + radius, y1, x2 - radius, y2), fill=fill_color)
        draw.rectangle((x1, y1 + radius, x2, y2 - radius), fill=fill_color)

        # 绘制四个圆角
        draw.pieslice(
            (x1, y1, x1 + 2 * radius, y1 + 2 * radius), 180, 270, fill=fill_color
        )
        draw.pieslice(
            (x2 - 2 * radius, y1, x2, y1 + 2 * radius), 270, 360, fill=fill_color
        )
        draw.pieslice(
            (x1, y2 - 2 * radius, x1 + 2 * radius, y2), 90, 180, fill=fill_color
        )
        draw.pieslice(
            (x2 - 2 * radius, y2 - 2 * radius, x2, y2), 0, 90, fill=fill_color
        )

    def _draw_rounded_rectangle_border(
        self,
        draw: ImageDraw.ImageDraw,
        bbox: tuple[int, int, int, int],
        border_color: Color,
        radius: int = 8,
        width: int = 1,
    ):
        """绘制圆角矩形边框"""
        x1, y1, x2, y2 = bbox

        # 绘制主体边框
        draw.rectangle(
            (x1 + radius, y1, x2 - radius, y1 + width), fill=border_color
        )  # 上
        draw.rectangle(
            (x1 + radius, y2 - width, x2 - radius, y2), fill=border_color
        )  # 下
        draw.rectangle(
            (x1, y1 + radius, x1 + width, y2 - radius), fill=border_color
        )  # 左
        draw.rectangle(
            (x2 - width, y1 + radius, x2, y2 - radius), fill=border_color
        )  # 右

        # 绘制四个圆角边框
        draw.arc(
            (x1, y1, x1 + 2 * radius, y1 + 2 * radius),
            180,
            270,
            fill=border_color,
            width=width,
        )
        draw.arc(
            (x2 - 2 * radius, y1, x2, y1 + 2 * radius),
            270,
            360,
            fill=border_color,
            width=width,
        )
        draw.arc(
            (x1, y2 - 2 * radius, x1 + 2 * radius, y2),
            90,
            180,
            fill=border_color,
            width=width,
        )
        draw.arc(
            (x2 - 2 * radius, y2 - 2 * radius, x2, y2),
            0,
            90,
            fill=border_color,
            width=width,
        )

    def _wrap_text(
        self, text: str | None, max_width: int, font_info: FontInfo
    ) -> list[str]:
        """优化的文本自动换行算法，考虑中英文字符宽度相同

        Args:
            text: 要处理的文本
            max_width: 最大宽度（像素）
            font_info: 字体信息对象

        Returns:
            换行后的文本列表
        """
        if not text:
            return []

        lines: list[str] = []
        paragraphs = text.splitlines()

        def is_punctuation(char: str) -> bool:
            """判断是否为不能为行首的标点符号"""
            return (
                char in "，。！？；：、）】》〉」』〕〗〙〛…—·”’" or char in ",.;:!?)]}"
            )

        for paragraph in paragraphs:
            if not paragraph:
                lines.append("")
                continue

            current_line = ""
            current_line_width = 0
            remaining_text = paragraph

            while remaining_text:
                next_char = remaining_text[0]
                char_width = font_info.get_char_width_fast(next_char)
                # 如果当前行为空，直接添加字符
                if not current_line:
                    current_line = next_char
                    current_line_width = char_width
                    remaining_text = remaining_text[1:]
                    continue

                # 如果是标点符号，直接添加到当前行（标点符号不应该单独成行）
                if is_punctuation(next_char):
                    current_line += next_char
                    current_line_width += char_width
                    remaining_text = remaining_text[1:]
                    continue

                # 测试添加下一个字符后的宽度
                test_width = current_line_width + char_width

                if test_width <= max_width:
                    # 宽度合适，继续添加
                    current_line += next_char
                    current_line_width = test_width
                    remaining_text = remaining_text[1:]
                else:
                    # 宽度超限，需要断行。行尾较短的英文单词、数字和时间整体移到下一行，避免把 10、06:00 拆开。
                    word = re.search(r"[A-Za-z0-9][A-Za-z0-9:./%-]*$", current_line) if re.match(r"[A-Za-z0-9]", next_char) else None
                    if word and 0 < word.start() and len(word.group()) <= 20:
                        lines.append(current_line[: word.start()])
                        current_line = word.group() + next_char
                        current_line_width = font_info.get_text_width(current_line)
                    else:
                        lines.append(current_line)
                        current_line = next_char
                        current_line_width = char_width
                    remaining_text = remaining_text[1:]

            # 保存最后一行
            if current_line:
                lines.append(current_line)

        return lines
