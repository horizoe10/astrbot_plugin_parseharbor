# main.py

import asyncio
import re
import time
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import At, Forward, Image, Json, Node, Nodes, Plain, Reply
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .core.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.clean import CacheCleaner
from .core.card_payload import CardPayloadExtractor
from .core.config import PluginConfig, migrate_config_file
from .core.debounce import Debouncer
from .core.download import Downloader
from .core.image_packer import ImagePacker
from .core.parsers import BaseParser, BilibiliParser
from .core.exception import ParseException, error_diagnostic, failure_reason
from .core.delivery_policy import DeliveryPolicyError
from .core.quota import ParseQuota, QuotaExceeded
from .core.render import Renderer
from .core.sender import MessageSender
from .core.utils import extract_json_url
from .core.video_to_gif import VideoToGif, VideoGifError
from .core.quoted_video import video_sources
from .core.data import DynamicContent, VideoContent

# AstrBot 先导入插件模块，再按 _conf_schema.json 加载配置；旧版平铺配置需要在此之前迁移。
migrate_config_file(Path(__file__).resolve().parent)


def command_aliases(name: str, *aliases: str) -> set[str]:
    """为指令名和别名各补一个带 / 的写法。

    AstrBot 的唤醒前缀为空时不会去掉消息开头的 /，"/登录B站" 匹配不到 "登录B站"。
    唤醒前缀为 / 时 AstrBot 会先去掉 /，原指令名照常匹配。
    """
    return {*aliases, *(f"/{command}" for command in (name, *aliases))}


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        # 下载器
        self.downloader = Downloader(self.cfg)
        # 渲染器，卡片上的平台表情通过下载器取图
        self.renderer = Renderer(self.cfg, self.downloader)
        # 防抖器
        self.debouncer = Debouncer(self.cfg)
        # 解析限额
        self.quota = ParseQuota(self.cfg)
        # 仲裁器
        self.arbiter = EmojiLikeArbiter()
        # 消息发送器
        self.sender = MessageSender(self.cfg, self.renderer)
        self.video_to_gif = VideoToGif(self.cfg)
        self._gif_tasks: set[asyncio.Task] = set()
        # 缓存清理器
        self.cleaner = CacheCleaner(self.cfg)
        # 关键词 -> Parser 映射
        self.parser_map: dict[str, BaseParser] = {}
        # 关键词 -> 正则 列表
        self.key_pattern_list: list[tuple[str, re.Pattern[str]]] = []
        self._split_locks: dict[str, asyncio.Lock] = {}
        self._split_cooldowns: dict[tuple[str, str], float] = {}

    async def initialize(self):
        """加载、重载插件时触发"""
        # 加载渲染器资源
        await asyncio.to_thread(Renderer.load_resources)
        # 注册解析器
        self._register_parser()

    async def terminate(self):
        """插件卸载时触发"""
        tasks = list(self._gif_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 关下载器里的会话
        await self.downloader.close()
        # 关所有解析器里的会话 (去重后的实例)
        unique_parsers = set(self.parser_map.values())
        for parser in unique_parsers:
            await parser.close_session()
        # 关缓存清理器
        await self.cleaner.stop()

    def _register_parser(self):
        """注册解析器（以 parser.enable 为唯一启用来源）"""
        # 所有 Parser 子类
        all_subclass = BaseParser.get_all_subclass()
        enabled_platforms = set(self.cfg.parser.enabled_platforms())

        enabled_classes: list[type[BaseParser]] = []
        enabled_names: list[str] = []
        for cls in all_subclass:
            platform_name = cls.platform.name

            if platform_name not in enabled_platforms:
                logger.debug(f"[parser] 平台未启用或未配置: {platform_name}")
                continue

            enabled_classes.append(cls)
            enabled_names.append(platform_name)

            # 一个平台一个 parser 实例
            parser = cls(self.cfg, self.downloader)

            # 关键词 → parser
            for keyword, _ in cls._key_patterns:
                self.parser_map[keyword] = parser

        logger.debug(f"启用平台: {'、'.join(enabled_names) if enabled_names else '无'}")

        # -------- 关键词-正则表（统一生成） --------
        patterns: list[tuple[str, re.Pattern[str]]] = []

        for cls in enabled_classes:
            for kw, pat in cls._key_patterns:
                patterns.append((kw, re.compile(pat) if isinstance(pat, str) else pat))

        # 长关键词优先，避免短词抢匹配
        # 显式音频前缀优先于同一 URL 中的普通平台域名。
        patterns.sort(key=lambda x: (x[0] not in {"ym", "bmBV"}, -len(x[0])))

        self.key_pattern_list = patterns

        logger.debug(f"[parser] 关键词-正则对已生成: {[kw for kw, _ in patterns]}")

    def _get_parser_by_type(self, parser_type):
        for parser in self.parser_map.values():
            if isinstance(parser, parser_type):
                return parser
        raise ValueError(f"未找到类型为 {parser_type} 的 parser 实例")

    async def _quoted_image_path(self, reply: Reply) -> Path | None:
        for component in reply.chain or []:
            if not isinstance(component, Image):
                continue
            value = next(
                (
                    str(getattr(component, name))
                    for name in ("file", "path", "url")
                    if getattr(component, name, None)
                ),
                "",
            )
            if value.startswith("file://"):
                return Path(unquote(urlparse(value).path.lstrip("/") if re.match(r"^/[A-Za-z]:", urlparse(value).path) else urlparse(value).path))
            candidate = Path(value)
            if candidate.is_file():
                return candidate
            if value.startswith("https://"):
                try:
                    return await self.downloader.download_img(value)
                except Exception:
                    return None
        return None

    @filter.command("拆图", alias=command_aliases("拆图", "拆分图片"))
    async def split_merged_image(self, event: AstrMessageEvent):
        """引用本插件的合成图或卡片，按清单逐张恢复原图。"""
        event.stop_event()
        if not self.cfg.media.merged_image_split_enabled:
            yield event.plain_result(
                "无法拆分图片：管理员已关闭“允许 /拆图”。Bot 没有尝试切割其他图片。"
            )
            return
        async for message in self._restore_quoted_images(event, merge=False):
            yield message

    @filter.command("取图", alias=command_aliases("取图", "提取图片"))
    async def extract_card_images(self, event: AstrMessageEvent):
        """引用本插件发送的卡片，把卡片里的原图合成长图发回。"""
        event.stop_event()
        if not self.cfg.media.card_image_extract_enabled:
            yield event.plain_result("无法提取图片：管理员已关闭“允许 /取图”。")
            return
        async for message in self._restore_quoted_images(event, merge=True):
            yield message

    async def _restore_quoted_images(self, event: AstrMessageEvent, *, merge: bool):
        """取回引用图片登记的原图。merge 为 True 时（/取图）合成长图发送，否则（/拆图）逐张发送。"""
        action, command = ("提取图片", "/取图") if merge else ("拆分图片", "/拆图")
        reply = next((seg for seg in event.get_messages() if isinstance(seg, Reply)), None)
        if reply is None:
            yield event.plain_result(
                f"无法{action}：这条指令没有引用图片。\n请引用本插件发送的卡片或合成图，再发送：\n{command}"
            )
            return
        quoted = await self._quoted_image_path(reply)
        if quoted is None:
            yield event.plain_result(
                f"无法{action}：当前适配器没有提供可读取的引用图片。Bot 没有跨会话搜索或猜测切割，请重新发送原解析链接。"
            )
            return
        lock = self._split_locks.setdefault(event.unified_msg_origin, asyncio.Lock())
        sender_getter = getattr(event, "get_sender_id", None)
        sender_id = str(sender_getter()) if callable(sender_getter) else "unknown"
        cooldown_key = (event.unified_msg_origin, sender_id)
        now = time.monotonic()
        if now - self._split_cooldowns.get(cooldown_key, 0.0) < 5.0:
            yield event.plain_result(f"无法{action}：操作过于频繁，请等待 5 秒后再试。")
            return
        if lock.locked():
            yield event.plain_result(f"无法{action}：当前会话已有拆图或取图任务，请等待完成后重试。")
            return
        async with lock:
            self._split_cooldowns[cooldown_key] = now
            try:
                match = self.sender.manifests.resolve(event.unified_msg_origin, quoted)
            except LookupError:
                yield event.plain_result(
                    f"无法{action}：引用内容不是本插件发送的卡片或合成图，或已经超过保留时间。\nBot 没有搜索其他会话，也没有进行猜测切割。\n请重新发送原解析链接。"
                )
                return
            paths = list(match.originals)
            if merge and len(paths) > 1:
                try:
                    pages = await ImagePacker(self.cfg.cache_dir, self.cfg.rendered_image_max_bytes).pack(paths)
                except Exception as exc:
                    logger.warning(f"取图合成失败 {error_diagnostic(exc)}")
                    yield event.plain_result("无法提取图片：图片合成失败。请引用卡片发送 /拆图 逐张取回原图。")
                    return
                # 登记合成图，之后引用它发送 /拆图 可以拆回单张。
                if self.cfg.media.merged_image_split_enabled:
                    for page in pages:
                        try:
                            self.sender.manifests.commit_page(
                                event.unified_msg_origin, "card_images", page, self.cfg.split_retention_seconds
                            )
                        except Exception as exc:
                            logger.warning(f"取图合成图登记失败，/拆图 将无法识别 {error_diagnostic(exc)}")
                paths = [page.path for page in pages]
            sent = 0
            for path in paths:
                try:
                    await event.send(event.chain_result([Image.fromFileSystem(str(path))]))
                    sent += 1
                    await asyncio.sleep(0.5)
                except Exception:
                    break
            if merge and (sent < len(paths) or len(match.originals) < match.expected):
                yield event.plain_result(
                    f"图片没有全部取回：卡片共有 {match.expected} 张图，其中 {match.expected - len(match.originals)} 张原图已失效；"
                    f"合成图应发 {len(paths)} 张，已发送 {sent} 张。如需全部原图，请重新发送原解析链接。"
                )
            elif not merge and (missing := match.expected - sent):
                yield event.plain_result(
                    f"原图恢复未完全成功：应有 {match.expected} 张，已发送 {sent} 张，缺失 {missing} 张。\nBot 已跳过无法验证的文件；如需全部原图，请重新发送原解析链接。"
                )

    @filter.command(
        "转gif",
        alias=command_aliases("转gif", "转GIF", "转Gif", "转gIf", "转giF", "转GIf", "转GiF", "转gIF"),
        priority=100,
    )
    async def convert_quoted_video(self, event: AstrMessageEvent):
        """引用一个视频后发送 /转gif，立即转换并返回 GIF 动画。"""
        event.stop_event()
        scope = event.unified_msg_origin
        if ((self.cfg.trigger.whitelist and scope not in self.cfg.trigger.whitelist) or scope in self.cfg.trigger.blacklist):
            await self._send_user_failure(event, "当前会话未允许使用解析功能，未转换视频。请联系管理员开启。")
            return
        if not self.cfg.media.video_to_gif_enabled:
            await self._send_user_failure(event, "管理员已关闭“允许 /转gif”，未转换视频。")
            return
        replies = [seg for seg in event.get_messages() if isinstance(seg, Reply)]
        if len(replies) != 1:
            await self._send_user_failure(event, "请引用一条包含单个视频、视频文件或视频链接的消息，再发送：\n/转gif")
            return
        if self.video_to_gif.lock.locked():
            await self._send_user_failure(event, "已有视频正在转 GIF，请等待完成后再试。未新增转换任务。")
            return
        task = asyncio.current_task()
        if task is not None:
            self._gif_tasks.add(task)
        try:
            async with self.video_to_gif.lock:
                if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                    raise VideoGifError("转换工具不可用。请管理员安装并配置 FFmpeg 和 ffprobe 后重试。")
                async with asyncio.timeout(600):
                    source_value, from_recent = await self._resolve_quoted_video(event, replies[0])
                    await event.send(event.plain_result(
                        "平台没有提供引用消息的内容，已选中本会话最近发送的视频，正在转换为无声 GIF，请稍候。"
                        if from_recent else
                        "已选中引用的视频，正在转换为无声 GIF，请稍候。"
                    ))
                    jobs = self.cfg.data_dir / "gif_jobs"
                    jobs.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(prefix="convert-", dir=jobs) as temp:
                        workspace = Path(temp)
                        source = await self.video_to_gif.acquire_source(
                            source_value, workspace, (self.cfg.cache_dir, Path(get_astrbot_temp_path())),
                        )
                        # 与自动视频压缩共用锁，避免两个 CPU 重任务同时运行。
                        async with self.sender.video_compressor._semaphore:
                            output = await self.video_to_gif.convert(source, workspace)
                        try:
                            await event.send(event.chain_result([Image.fromFileSystem(str(output))]))
                        except Exception as exc:
                            raise VideoGifError("GIF 已生成，但消息平台发送失败。临时文件已清理，请稍后重新引用重试。") from exc
        except VideoGifError as exc:
            logger.warning(f"引用视频转 GIF 失败 {error_diagnostic(exc)}")
            await self._send_user_failure(event, f"转 GIF 失败：{exc}")
        except TimeoutError:
            await self._send_user_failure(event, "转 GIF 超时，任务已停止并清理临时文件。请使用更短的视频重试。")
        except Exception as exc:
            logger.error(f"引用视频转 GIF 异常 {error_diagnostic(exc)}")
            await self._send_user_failure(event, "转 GIF 失败：无法完成引用视频的读取或处理。任务已停止，请重新上传短视频后再试。")
        finally:
            if task is not None:
                self._gif_tasks.discard(task)

    async def _resolve_quoted_video(self, event: AstrMessageEvent, reply: Reply) -> tuple[str, bool]:
        candidates = video_sources(reply.chain)
        if not candidates:
            candidates = self.sender.video_quotes.lookup(event.unified_msg_origin, reply.id)
        if len(candidates) == 1:
            return candidates[0], False
        if len(candidates) > 1:
            raise VideoGifError("引用中有多个视频，未自动选择。请单独引用想转换的视频消息。")
        # QQ 官方等平台发送后不返回消息 ID，引用 Bot 的视频时只给出空引用；
        # 只有引用内容为空或仅是合并转发占位时，才使用本会话最近由插件发出的视频。
        placeholder_only = all(isinstance(seg, (Forward, Node, Nodes)) for seg in reply.chain or [])
        if placeholder_only and not (reply.message_str or getattr(reply, "text", "")):
            recent = self.sender.video_quotes.recent(event.unified_msg_origin)
            if len(recent) == 1:
                return recent[0], True
        texts = [seg.text for seg in reply.chain or [] if isinstance(seg, Plain)]
        for seg in reply.chain or []:
            if isinstance(seg, Json):
                link = CardPayloadExtractor.extract_standard_json(seg.data)
                if link:
                    texts.append(link)
        texts.append(str(getattr(reply, "message_str", "") or ""))
        urls = list(dict.fromkeys(re.findall(r'https?://[^\s<>"\]]+', " ".join(texts))))
        if len(urls) != 1:
            raise VideoGifError("引用中没有唯一可读取的视频。请重新发送视频或单个完整视频链接，再引用并发送 /转gif。")
        url = urls[0].rstrip(".,，。)")
        # 只选择已有启用解析器支持的链接；不把任意网页当作视频下载。
        for keyword, pattern in self.key_pattern_list:
            if keyword in url and (matched := pattern.search(url)):
                result = await self.parser_map[keyword].parse(keyword, matched)
                contents = list(result.contents)
                for group in result.send_groups:
                    contents.extend(group.contents)
                if result.repost:
                    contents.extend(result.repost.contents)
                videos = list({id(item): item for item in contents if isinstance(item, (VideoContent, DynamicContent))}.values())
                if len(videos) != 1:
                    raise VideoGifError("引用链接没有唯一的视频，未进行转换。请引用单个视频消息。")
                return str(await videos[0].get_path()), False
        raise VideoGifError("引用链接不属于已启用的视频解析器。请直接上传视频文件后再引用。")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """统一保护消息入口，任何平台数据变化都不能冒泡成宿主插件异常。"""
        try:
            await self._handle_message(event)
        except ParseException as exc:
            logger.warning(f"链接提取失败 {error_diagnostic(exc)}")
            await self._send_user_failure(
                event,
                f"链接提取失败：{failure_reason(exc)}。\n本次未进入发送阶段。",
            )
        except Exception as exc:
            logger.error(f"消息入口处理失败 {error_diagnostic(exc)}")
            await self._send_user_failure(
                event,
                "链接解析暂时失败：Bot 在处理消息或平台响应时遇到未预期错误。\n"
                "Bot 已停止本次处理，已经发送的内容不会撤回。\n"
                "请稍后重试；如果持续失败，请管理员携带同一时间段的插件日志反馈。",
            )

    @staticmethod
    async def _send_user_failure(event: AstrMessageEvent, message: str) -> None:
        """失败提示本身发送失败时也不得再次击穿 AstrBot 事件处理器。"""
        try:
            await event.send(event.plain_result(message))
        except Exception:
            logger.error("解析失败提示发送失败")

    async def _handle_message(self, event: AstrMessageEvent):
        """消息的统一入口"""
        umo = event.unified_msg_origin

        # 白名单
        if self.cfg.trigger.whitelist and umo not in self.cfg.trigger.whitelist:
            return

        # 黑名单
        if self.cfg.trigger.blacklist and umo in self.cfg.trigger.blacklist:
            return

        # 消息链
        chain = event.get_messages()
        if not chain:
            return

        # 命令有独立高优先级处理器，避免又解析引用内容并重复发送原视频。
        command_text = "".join(seg.text for seg in chain if isinstance(seg, Plain)).strip()
        if re.fullmatch(r"/?转gif", command_text, flags=re.IGNORECASE):
            return
        if self.cfg.media.video_to_gif_enabled:
            try:
                self.sender.video_quotes.remember(
                    umo, getattr(getattr(event, "message_obj", None), "message_id", None), video_sources(chain),
                )
            except VideoGifError:
                pass  # 仅标识、无媒体地址的普通消息仍交给原分发流程。

        text = event.message_str

        # 普通完整 URL 优先，平台卡片不得覆盖用户明确粘贴的链接。
        explicit_url = re.search(r"https?://[^\s\"'<>\\]+", text or "")
        bilibili_card_title: str | None = None

        # 指定机制：专门@其他bot的消息不解析
        self_id = event.get_self_id()
        mentioned_ids: set[str] = set()
        for seg in chain:
            if isinstance(seg, At):
                mentioned_ids.add(str(seg.qq))
            elif isinstance(seg, Plain):
                mentioned_ids.update(re.findall(r"<@!?([^>\s]+)>", seg.text))
        if (
            self.cfg.trigger.require_at_in_group
            and not isinstance(event, AiocqhttpMessageEvent)
            and event.get_message_type() == MessageType.GROUP_MESSAGE
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return
        if (
            mentioned_ids
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return

        # 卡片解析：扫描整条消息链，兼容 @ + JSON 卡片等组合消息。
        for seg in chain:
            if explicit_url:
                break
            if not isinstance(seg, Json):
                continue
            if CardPayloadExtractor.is_weibo_miniapp(seg.data):
                logger.debug("静默忽略微博 QQ 小程序/ARK 卡片")
                continue
            parsed_url = CardPayloadExtractor.extract_standard_json(seg.data)
            logger.debug(f"Json组件包含可解析链接: {bool(parsed_url)}")
            if parsed_url:
                text = parsed_url
                break
            bilibili_card_title = CardPayloadExtractor.extract_bilibili_title(seg.data)

        # 仅在类名/模块明确表示 QQ 官方适配器时受限读取原始 ARK/msg_elements。
        if not explicit_url:
            event_type = f"{event.__class__.__module__}.{event.__class__.__name__}".lower()
            if "qq" in event_type and "official" in event_type:
                raw_message = getattr(getattr(event, "message_obj", None), "raw_message", None)
                raw_target = CardPayloadExtractor.extract_qq_raw(raw_message)
                if raw_target:
                    text = raw_target

        if not explicit_url and bilibili_card_title and not re.search(r"(?:BV[0-9A-Za-z]{10}|av\d{6,})", text or ""):
            try:
                parser: BilibiliParser = self._get_parser_by_type(BilibiliParser)  # type: ignore
                text = await parser.strict_title_lookup(bilibili_card_title)
            except (ParseException, ValueError):
                await event.send(event.plain_result(
                    "无法解析这张 B站卡片：卡片没有可靠链接，标题也无法唯一对应一个视频。\nBot 没有选择相似结果，以免发送错误内容。\n请复制完整 B站链接后重试。"
                ))
                return

        # 引用解析
        reply_seg = next((seg for seg in chain if isinstance(seg, Reply)), None)
        if self.cfg.trigger.enable_reply_parse and not explicit_url and reply_seg and reply_seg.chain:
            reply_texts = []
            for seg in reply_seg.chain:
                if isinstance(seg, Plain):
                    reply_texts.append(seg.text)
                elif isinstance(seg, Json):
                    reply_texts.append(extract_json_url(seg.data))
            if reply_texts:
                reply_text = "".join(t for t in reply_texts if t)
                if reply_text:
                    text = reply_text

        if not text:
            return

        # 核心匹配逻辑 ：关键词 + 正则双重判定，汇集了所有解析器的正则对。
        keyword: str = ""
        searched: re.Match[str] | None = None
        for kw, pat in self.key_pattern_list:
            if kw not in text:
                continue
            if m := pat.search(text):
                keyword, searched = kw, m
                break
        if searched is None:
            return
        logger.debug(f"匹配平台入口: {keyword}")

        # 仲裁机制
        if (
            self.cfg.trigger.arbiter
            and isinstance(event, AiocqhttpMessageEvent)
            and not event.is_private_chat()
        ):
            raw = event.message_obj.raw_message
            if not isinstance(raw, dict):
                logger.warning(f"Unexpected raw_message type: {type(raw)}")
                return
            is_win = await self.arbiter.compete(
                bot=event.bot,
                ctx=ArbiterContext(
                    message_id=int(raw["message_id"]),
                    msg_time=int(raw["time"]),
                    self_id=int(raw["self_id"]),
                ),
            )
            if not is_win:
                logger.debug("Bot在仲裁中输了, 跳过解析")
                return
            logger.debug("Bot在仲裁中胜出, 准备解析...")

        # 基于link防抖
        link = searched.group(0)
        if self.debouncer.hit_link(umo, link):
            logger.debug("链接正在处理或近期发送成功，跳过重复请求")
            return

        parser = self.parser_map[keyword]
        success = False
        reserved_resource = None
        quota_ticket = None
        # 只有发送阶段正常结束才算一次解析，其余提前结束的路径都撤销计数。
        quota_counted = False
        try:
            quota_ticket = self.quota.reserve(event)
            policy = self.sender.policy_resolver.resolve(parser.platform.name)
            # 解析
            parse_res = await parser.parse(keyword, searched)

            # 基于资源ID防抖
            resource_id = parse_res.get_resource_id()
            if self.debouncer.hit_resource(umo, resource_id):
                logger.debug("资源正在处理或近期发送成功，跳过重复请求")
                return
            reserved_resource = resource_id

            # 发送
            report = await self.sender.send_parse_result(event, parse_res, policy)
            quota_counted = True
            success = report.complete
        except QuotaExceeded as exc:
            if exc.notice is not None:
                await self._send_user_failure(event, exc.notice)
            return
        except DeliveryPolicyError as exc:
            logger.warning(f"发送配置无有效输出 platform={parser.platform.name} {error_diagnostic(exc)}")
            await self._send_user_failure(event, "当前发送配置没有启用有效输出，未进行解析和下载。请管理员检查全局卡片开关及该平台的发送选项。")
        except ParseException as exc:
            # 可预期的平台/内容失败不应冒泡成 AstrBot 的“插件处理函数异常”。
            if exc.code == "ignored":
                # 推测性匹配（如消息中的纯数字）没有对应内容时，视为普通消息。
                logger.debug(f"推测匹配未命中 platform={parser.platform.name}")
                return
            logger.warning(
                f"解析失败 platform={parser.platform.name}, "
                f"{error_diagnostic(exc)}"
            )
            await self._send_user_failure(
                event,
                f"{parser.platform.display_name}解析失败：{failure_reason(exc)}。\n"
                "本次未进入发送阶段；已解除防抖限制，可重新尝试。",
            )
        except Exception as exc:
            # 其他解析器即使遇到未覆盖的数据结构，也只记录内部堆栈，绝不向普通用户暴露。
            logger.error(f"解析处理失败 platform={parser.platform.name} {error_diagnostic(exc)}")
            await self._send_user_failure(
                event,
                f"{parser.platform.display_name}解析暂时失败：Bot 在处理平台响应时遇到未预期错误。\n"
                "Bot 已停止本次处理，已经发送的内容不会撤回。\n"
                "请稍后重试；如果持续失败，请管理员携带同一时间段的插件日志反馈。",
            )
        finally:
            if not quota_counted:
                self.quota.release(quota_ticket)
            self.debouncer.finish_link(umo, link, success)
            if reserved_resource is not None:
                self.debouncer.finish_resource(umo, reserved_resource, success)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("开启解析", alias=command_aliases("开启解析"))
    async def open_parser(self, event: AstrMessageEvent):
        """开启当前会话的解析"""
        umo = event.unified_msg_origin
        self.cfg.remove_blacklist(umo)
        yield event.plain_result("当前会话的解析已开启")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("关闭解析", alias=command_aliases("关闭解析"))
    async def close_parser(self, event: AstrMessageEvent):
        """关闭当前会话的解析"""
        umo = event.unified_msg_origin
        self.cfg.add_blacklist(umo)
        yield event.plain_result("当前会话的解析已关闭")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("登录B站", alias=command_aliases("登录B站", "blogin", "登录b站"))
    async def login_bilibili(self, event: AstrMessageEvent):
        """扫码登录B站"""
        parser: BilibiliParser = self._get_parser_by_type(BilibiliParser)  # type: ignore
        qrcode = await parser.login.login_with_qrcode()
        yield event.chain_result([Image.fromBytes(qrcode)])
        async for msg in parser.login.check_qr_state():
            yield event.plain_result(msg)

    async def parse_url(self, url: str):
        """供其他插件调用的公开解析 API：传入 URL 解析并返回 ParseResult 对象"""
        for kw, pat in self.key_pattern_list:
            if kw in url and (m := pat.search(url)):
                return await self.parser_map[kw].parse(kw, m)
        raise ValueError(f"未匹配到支持的解析器: {url}")

    async def parse_and_send(self, event: AstrMessageEvent, url: str) -> bool:
        """遵守会话与输出配置；只有所选内容完整发送才返回 True。"""
        umo = event.unified_msg_origin
        if (self.cfg.trigger.whitelist and umo not in self.cfg.trigger.whitelist) or umo in self.cfg.trigger.blacklist:
            return False
        for keyword, pattern in self.key_pattern_list:
            if keyword in url and (matched := pattern.search(url)):
                parser = self.parser_map[keyword]
                try:
                    quota_ticket = self.quota.reserve(event)
                except QuotaExceeded as exc:
                    if exc.notice is not None:
                        await self._send_user_failure(event, exc.notice)
                    return False
                quota_counted = False
                try:
                    policy = self.sender.policy_resolver.resolve(parser.platform.name)
                    result = await parser.parse(keyword, matched)
                    report = await self.sender.send_parse_result(event, result, policy)
                    quota_counted = True
                    return report.complete
                finally:
                    if not quota_counted:
                        self.quota.release(quota_ticket)
        raise ValueError("未匹配到支持的解析器")

    @filter.llm_tool(name="parse_media_url")
    async def llm_parse_media_url(self, event: AstrMessageEvent, url: str) -> str:
        """
        解析用户提供的视频、图集或音频链接并自动发送解析结果。

        Args:
            url(string): 待解析的视频或图文等媒体链接
        """
        try:
            complete = await self.parse_and_send(event, url)
            return "链接解析成功并已发送" if complete else "本次未完整发送，可能受会话配置限制、解析限额限制或部分媒体处理失败；请查看会话提示，不要声称已全部发送。"
        except Exception as exc:
            logger.warning(f"外部链接解析失败 {error_diagnostic(exc)}")
            return "链接解析失败：" + failure_reason(exc)
