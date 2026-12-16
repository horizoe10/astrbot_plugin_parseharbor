from __future__ import annotations

from itertools import chain
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import logger
from astrbot.core.message.components import BaseMessageComponent, File, Image, Node, Nodes, Plain, Record, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from .composite_manifest_store import CompositeManifestStore
from .config import PluginConfig
from .data import AudioContent, DynamicContent, FileContent, GraphicsContent, ImageContent, MediaContent, ParseResult, TextContent, VideoContent
from .delivery_policy import DeliveryPolicy, DeliveryPolicyResolver
from .document import DividerBlock, ImageBlock, block_text, iter_delivery_blocks
from .exception import DownloadException, error_diagnostic
from .gif_compressor import GifCompressionError, GifCompressor
from .image_packer import ImagePacker, PackedPage
from .render import Renderer
from .video_compressor import VideoCompressionError, VideoCompressor
from .quoted_video import QuotedVideoStore
from .utils import transcode_video_audio_to_lc


@dataclass
class DeliveryReport:
    card_pages_sent: int = 0
    full_messages_sent: int = 0
    failed: bool = False
    media_skipped: int = 0

    @property
    def complete(self) -> bool:
        return not self.failed and bool(self.card_pages_sent or self.full_messages_sent)


class MessageSender:
    """先发送卡片，再按原顺序独立选择正文和媒体。视频内容可以按平台设置直接发视频，不发卡片。"""

    def __init__(self, config: PluginConfig, renderer: Renderer):
        self.cfg = config
        self.renderer = renderer
        self.policy_resolver = DeliveryPolicyResolver(config)
        self.manifests = CompositeManifestStore(config.merge_restore_dir)
        self.video_compressor = VideoCompressor(config.cache_dir, config.video_compress_max_bytes)
        self.gif_compressor = GifCompressor(config.cache_dir, config.rendered_image_max_bytes)
        self.video_quotes = QuotedVideoStore()

    @staticmethod
    def _image(path: Path) -> Image:
        return Image.fromFileSystem(str(path))

    @staticmethod
    def _video(path: Path) -> Video:
        return Video.fromFileSystem(str(path))

    @staticmethod
    def _record(path: Path) -> Record:
        return Record.fromFileSystem(str(path))

    @staticmethod
    def _file_uri(path: Path) -> str:
        return path.resolve().as_uri()

    @staticmethod
    def _iter_contents(result: ParseResult):
        return chain(result.contents, result.repost.contents if result.repost else ())

    def _ordered_contents(self, result: ParseResult) -> list[MediaContent]:
        if result.send_groups:
            # 平台指定的发送分组优先，此时文档只用于卡片排版。
            return [content for group in result.send_groups for content in group.contents]
        if result.document is None:
            return list(self._iter_contents(result))
        ordered: list[MediaContent] = []
        for block in iter_delivery_blocks(result.document.blocks):
            if isinstance(block, ImageBlock):
                ordered.append(block.source)
                if block.caption:
                    ordered.append(TextContent(block.caption))
            elif isinstance(block, DividerBlock):
                ordered.append(TextContent("────────"))
            else:
                text = block_text(block).strip()
                if text:
                    ordered.append(TextContent(text))
        return ordered

    async def _send_card_phase(self, event: AstrMessageEvent, result: ParseResult, policy: DeliveryPolicy, report: DeliveryReport) -> bool:
        """发送卡片页；全部页都发送成功时返回 True。"""
        if not policy.send_card:
            return False
        try:
            pages = await self.renderer.render_card(result, max_bytes=policy.rendered_image_max_bytes)
            if not pages:
                raise RuntimeError("渲染器没有生成卡片页")
        except Exception as exc:
            report.failed = True
            logger.error(f"卡片渲染失败 platform={result.platform.name} {error_diagnostic(exc)}")
            return False
        for page in pages:
            try:
                await event.send(event.chain_result([self._image(page)]))
                report.card_pages_sent += 1
            except Exception as exc:
                report.failed = True
                logger.error(f"卡片发送失败 platform={result.platform.name} {error_diagnostic(exc)}")
                return False
        if self.cfg.media.card_image_extract_enabled:
            await self._remember_card_images(event, result, pages)
        return True

    async def _remember_card_images(self, event: AstrMessageEvent, result: ParseResult, pages: list[Path]) -> None:
        """为每页卡片登记卡片里的原图，引用任意一页发送 /取图 都能取回整张卡片的图片。"""
        paths = [path for content in self.renderer.card_images(result) if (path := await self._download(content))]
        if not paths:
            return
        for page in pages:
            try:
                packed = PackedPage(page, tuple(paths), page.stat().st_size, self.manifests._hash(page))
                self.manifests.commit_page(event.unified_msg_origin, result.platform.name, packed, self.cfg.split_retention_seconds)
            except Exception as exc:
                logger.warning(f"卡片原图登记失败，/取图 将无法识别这张卡片 {error_diagnostic(exc)}")

    async def _download(self, content: MediaContent) -> Path | None:
        try:
            path = await content.get_path()
            if not path.is_file() or path.stat().st_size == 0:
                raise DownloadException("媒体文件不存在或为空")
            return path
        except Exception as exc:
            logger.warning(f"媒体获取失败 kind={type(content).__name__} {error_diagnostic(exc)}")
            return None

    async def _prepare_image_batch(self, event: AstrMessageEvent, result: ParseResult, policy: DeliveryPolicy, batch: list[tuple[ImageContent, Path]]) -> list[BaseMessageComponent]:
        if len(batch) < 2 or not policy.merge_images:
            return [self._image(path) for _, path in batch]
        paths = [path for _, path in batch]
        try:
            pages = await ImagePacker(self.cfg.cache_dir, policy.rendered_image_max_bytes).pack(paths)
            if policy.split_merged_image:
                for page in pages:
                    self.manifests.commit_page(event.unified_msg_origin, result.platform.name, page, policy.split_retention_seconds)
            return [self._image(page.path) for page in pages]
        except Exception as exc:
            logger.warning(f"图片合并失败，已回退原图 platform={result.platform.name} {error_diagnostic(exc)}")
            return [self._image(path) for path in paths]

    async def _build_full_segments(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        policy: DeliveryPolicy,
        report: DeliveryReport,
        images_in_card: set[int],
    ) -> list[BaseMessageComponent]:
        """images_in_card 是卡片里已完整显示的图片下载任务 id，这些静态图不再单独发送。"""
        segments: list[BaseMessageComponent] = []
        batch: list[tuple[ImageContent, Path]] = []

        async def flush() -> None:
            nonlocal batch
            if batch:
                segments.extend(await self._prepare_image_batch(event, result, policy, batch))
                batch = []

        gif = self.gif_compressor
        video = self.video_compressor
        ordered: list[MediaContent] = []
        for content in self._ordered_contents(result):
            # 拆开图文 DTO，只影响单独发送的内容，不改写卡片输入。
            if isinstance(content, GraphicsContent):
                if content.text:
                    ordered.append(TextContent(content.text))
                ordered.append(ImageContent(content.path_task))
                if content.alt:
                    ordered.append(TextContent(content.alt))
            else:
                ordered.append(content)
        for content in ordered:
            if isinstance(content, TextContent):
                await flush()
                if policy.send_text and content.text:
                    segments.append(Plain(content.text))
                continue
            if not policy.send_media:
                continue
            path = await self._download(content)
            if path is None:
                report.failed = True
                report.media_skipped += 1
                await flush()
                if self.cfg.delivery.show_download_fail_tip:
                    segments.append(Plain("此项媒体下载失败，Bot 已跳过并继续发送其他内容。"))
                continue
            if isinstance(content, ImageContent):
                if gif.is_animated_gif(path):
                    await flush()
                    try:
                        segments.append(self._image(await gif.prepare(path)))
                    except GifCompressionError:
                        report.failed = True
                        report.media_skipped += 1
                        segments.append(Plain("动画图片发送失败：Bot 已尝试保持 GIF 动画压缩，但仍超过大小限制。请打开原链接查看。"))
                elif id(content.path_task) in images_in_card:
                    continue
                else:
                    batch.append((content, path))
            elif isinstance(content, (VideoContent, DynamicContent)):
                await flush()
                async with video._semaphore:
                    path = await transcode_video_audio_to_lc(path)
                if policy.compress_video and isinstance(content, VideoContent):
                    try:
                        path = await video.prepare(path)
                    except VideoCompressionError as exc:
                        logger.warning(f"视频压缩失败 {error_diagnostic(exc)}")
                        # 没有可靠的适配器上传上限时，不用资源下载上限证明原视频可发送。
                        report.failed = True
                        report.media_skipped += 1
                        segments.append(Plain("视频压缩失败：未能达到配置的目标大小。Bot 已跳过该视频并保留其他内容，请打开原文查看或请管理员检查 FFmpeg。"))
                        continue
                elif path.stat().st_size > self.cfg.max_size:
                    report.failed = True
                    report.media_skipped += 1
                    segments.append(Plain("视频音轨兼容处理后超过资源大小上限，Bot 已跳过该视频。请降低源视频大小或开启视频压缩后重试。"))
                    continue
                segments.append(self._video(path))
            elif isinstance(content, AudioContent):
                await flush()
                segments.append(File(name=path.name, file=self._file_uri(path)) if self.cfg.delivery.audio_to_file else self._record(path))
            elif isinstance(content, FileContent):
                await flush()
                segments.append(File(name=path.name, file=self._file_uri(path)))
        await flush()
        return segments

    def _merge_if_needed(self, event: AstrMessageEvent, segments: list[BaseMessageComponent]) -> list[BaseMessageComponent]:
        if "qqofficial" in type(event).__module__.lower().replace("_", ""):
            return segments
        if self.cfg.delivery.forward_threshold <= 0 or len(segments) < self.cfg.delivery.forward_threshold:
            return segments
        nodes = Nodes([])
        for segment in segments:
            nodes.nodes.append(Node(uin=event.get_self_id(), name="解析器", content=[segment]))
        return [nodes]

    async def send_parse_result(self, event: AstrMessageEvent, result: ParseResult, policy: DeliveryPolicy | None = None) -> DeliveryReport:
        policy = policy or self.policy_resolver.resolve(result.platform.name)
        report = DeliveryReport()
        # 开了“有视频时不发卡片”的视频内容先不发卡片，等确认视频能发出再决定。
        card_deferred = policy.skip_card_for_video and result.is_video
        card_sent = not card_deferred and await self._send_card_phase(event, result, policy, report)
        # 卡片完整发出后，卡片里已经完整显示的静态图不再单独发送；卡片失败时照常全部发送。
        images_in_card: set[int] = set()
        if card_sent and self.cfg.delivery.skip_images_in_card:
            images_in_card = {id(content.path_task) for content in self.renderer.card_images(result)}
        if policy.send_text or policy.send_media:
            try:
                segments = await self._build_full_segments(event, result, policy, report, images_in_card)
                ordered_from_document = result.document is not None and not result.send_groups
                if policy.send_text and not ordered_from_document and result.text and not any(
                    isinstance(content, TextContent) and content.text == result.text
                    for content in self._ordered_contents(result)
                ):
                    segments.insert(0, Plain(result.text))
                if policy.send_text and not segments and result.extra.get("info"):
                    segments = [Plain(str(result.extra["info"]))]
                if card_deferred and not any(isinstance(segment, Video) for segment in segments):
                    # 视频下载失败或超出限制，没有视频可发，补发卡片。
                    await self._send_card_phase(event, result, policy, report)
                if not segments and not report.card_pages_sent and not report.failed:
                    report.failed = True
                    await event.send(event.plain_result(
                        "这条内容没有可按当前选项单独发送的正文或媒体。未改变你的选择；"
                        "请开启卡片或相应内容类型后重试。"
                    ))
                    return report
                for segment in self._merge_if_needed(event, segments):
                    try:
                        receipt = await event.send(event.chain_result([segment]))
                        report.full_messages_sent += 1
                        try:
                            if self.cfg.media.video_to_gif_enabled:
                                self.video_quotes.remember_sent(event.unified_msg_origin, receipt, segment)
                        except Exception as exc:
                            logger.debug(f"视频引用回执未记录 {error_diagnostic(exc)}")
                    except Exception as exc:
                        report.failed = True
                        logger.error(f"正文/媒体消息发送失败 platform={result.platform.name} {error_diagnostic(exc)}")
            except Exception as exc:
                report.failed = True
                logger.error(f"正文/媒体构建失败 platform={result.platform.name} {error_diagnostic(exc)}")
        if not report.complete:
            report.failed = True
            try:
                await event.send(event.plain_result(
                    f"本次发送未全部完成：已发送 {report.card_pages_sent} 页卡片、"
                    f"{report.full_messages_sent} 条正文/媒体消息，跳过 {report.media_skipped} 项媒体。\n"
                    "已保留成功发送的内容。请稍后重试；重试可能重复已有内容，持续失败请管理员查看日志。"
                ))
            except Exception as exc:
                logger.warning(f"发送结果提示失败 {error_diagnostic(exc)}")
        return report
