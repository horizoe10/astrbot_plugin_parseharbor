from __future__ import annotations

import json
import os
import tempfile
import zoneinfo
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType, UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.context import Context
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
)


class ConfigNode:
    """
    配置节点, 把 dict 变成强类型对象。

    规则：
    - schema 来自子类类型注解
    - 声明字段：读写，写回底层 dict
    - 未声明字段和下划线字段：仅挂载属性，不写回
    - 支持 ConfigNode 多层嵌套（lazy + cache）
    """

    _SCHEMA_CACHE: dict[type, dict[str, type]] = {}
    _FIELDS_CACHE: dict[type, set[str]] = {}

    @classmethod
    def _schema(cls) -> dict[str, type]:
        return cls._SCHEMA_CACHE.setdefault(cls, get_type_hints(cls))

    @classmethod
    def _fields(cls) -> set[str]:
        return cls._FIELDS_CACHE.setdefault(
            cls,
            {k for k in cls._schema() if not k.startswith("_")},
        )

    @staticmethod
    def _is_optional(tp: type) -> bool:
        if get_origin(tp) in (Union, UnionType):
            return type(None) in get_args(tp)
        return False

    def __init__(self, data: MutableMapping[str, Any]):
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "_children", {})
        for key, tp in self._schema().items():
            if key.startswith("_"):
                continue
            if key in data:
                continue
            if hasattr(self.__class__, key):
                continue
            if self._is_optional(tp):
                continue
            logger.warning(f"[config:{self.__class__.__name__}] 缺少字段: {key}")

    def __getattr__(self, key: str) -> Any:
        if key in self._fields():
            value = self._data.get(key)
            tp = self._schema().get(key)

            if isinstance(tp, type) and issubclass(tp, ConfigNode):
                children: dict[str, ConfigNode] = self.__dict__["_children"]
                if key not in children:
                    if not isinstance(value, MutableMapping):
                        raise TypeError(
                            f"[config:{self.__class__.__name__}] "
                            f"字段 {key} 期望 dict，实际是 {type(value).__name__}"
                        )
                    children[key] = tp(value)
                return children[key]

            return value

        if key in self.__dict__:
            return self.__dict__[key]

        raise AttributeError(key)

    def __setattr__(self, key: str, value: Any) -> None:
        if key in self._fields():
            self._data[key] = value
            return
        object.__setattr__(self, key, value)

    def raw_data(self) -> Mapping[str, Any]:
        """
        底层配置 dict 的只读视图
        """
        return MappingProxyType(self._data)

    def save_config(self) -> None:
        """
        保存配置到磁盘（仅允许在根节点调用）
        """
        if not isinstance(self._data, AstrBotConfig):
            raise RuntimeError(
                f"{self.__class__.__name__}.save_config() 只能在根配置节点上调用"
            )
        self._data.save_config()


class ConfigNodeContainer:
    """
    配置节点容器, 把 list 的 dict 变成 dict 的对象集合。

    - nodes: list[dict[str, Any]]
    - item_cls 用于包装 dict 成强类型节点
    - key_name 作为属性名访问, 默认为 "__template_key"
    """

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        item_cls: type[ConfigNode],
        key_name="__template_key",
    ):
        self._nodes: dict[str, ConfigNode] = {}
        for node in nodes:
            key = node.get(key_name)
            if not key:
                logger.warning(f"[node] 缺少 {key_name}，已跳过")
                continue
            if key in self._nodes:
                logger.warning(f"[node] {key} 重复配置，已覆盖")
            self._nodes[key] = item_cls(node)

    def __getattr__(self, name: str) -> ConfigNode:
        if name in self._nodes:
            return self._nodes[name]
        raise AttributeError(name)

    def __iter__(self):
        return iter(self._nodes.values())

    def keys(self):
        return self._nodes.keys()

    def items(self):
        return self._nodes.items()


# ================ 插件自定义配置 ==================


class ParserItem(ConfigNode):
    __template_key: str
    enable: bool
    use_proxy: bool
    cookies: str | None
    show_body_text: bool | None
    use_original_image: bool | None
    mixed_layout: bool | None
    show_work_content: bool | None
    text_max_length: int | None
    video_send_mode: str | None
    video_codec_list: list | None
    video_quality: str | None
    video_codec: str | None
    video_format: str | None
    block_pcdn: bool | None
    metube_url: str | None
    wait_timeout: int | None
    delete_after_fetch: bool | None
    nsfw: str | None
    max_page: int | None
    image_send_mode: str | None
    send_blue_links: bool | None
    qzone_credential_source: str | None
    snowluma_http_url: str | None
    snowluma_access_token: str | None
    snowluma_credential_cache_seconds: int | None
    send_card: bool
    send_text: bool
    send_media: bool
    merge_images: bool
    skip_card_for_video: bool

    @property
    def name(self) -> str:
        return self._data.get("__template_key")


class ParserConfig(ConfigNodeContainer):
    acfun: ParserItem
    allcpp: ParserItem
    bilibili: ParserItem
    douyin: ParserItem
    instagram: ParserItem
    kuaishou: ParserItem
    metube: ParserItem
    ncm: ParserItem
    nga: ParserItem
    tiktok: ParserItem
    twitter: ParserItem
    weibo: ParserItem
    xiaoheihe: ParserItem
    tieba: ParserItem
    zhihu: ParserItem
    xhs: ParserItem
    youtube: ParserItem
    shipinhao: ParserItem
    qzone: ParserItem
    wechat_mp: ParserItem

    def __init__(self, nodes: list[dict[str, Any]]):
        super().__init__(nodes, item_cls=ParserItem)

    def platforms(self) -> list[str]:
        return list(self._nodes.keys())

    def enabled_platforms(self) -> list[str]:
        # 已停用的平台允许保留历史配置，但不能重新激活。
        retired = {"iwara", "pixiv", "nhentai", "jmcomic"}
        return [k for k, v in self._nodes.items() if k not in retired and getattr(v, "enable", True)]


class TriggerConfig(ConfigNode):
    whitelist: list[str]
    blacklist: list[str]
    require_at_in_group: bool
    enable_reply_parse: bool
    arbiter: bool
    debounce_interval: int


class DeliveryConfig(ConfigNode):
    media_card_enabled: bool
    skip_images_in_card: bool
    card_hot_comments: bool
    rendered_image_max_size_mib: int
    forward_threshold: int
    audio_to_file: bool
    show_download_fail_tip: bool


class NetworkConfig(ConfigNode):
    proxy: str | None
    source_max_size: int
    source_max_minute: int
    download_timeout: int
    download_retry_times: int
    common_timeout: int


class MediaConfig(ConfigNode):
    video_compress_enabled: bool
    video_compress_max_size_mib: int
    video_to_gif_enabled: bool
    video_to_gif_max_seconds: int
    merged_image_split_enabled: bool
    merged_image_split_retention_hours: int
    card_image_extract_enabled: bool


class MaintenanceConfig(ConfigNode):
    clean_cron: str


class QuotaConfig(ConfigNode):
    enabled: bool
    hourly_limit: int
    daily_limit: int
    weekly_limit: int
    monthly_limit: int
    exempt_users: list[str]
    exempt_admins: bool


# 配置页分组与组内字段。旧版配置中的同名平铺字段会被迁移到对应分组。
CONFIG_GROUP_KEYS: dict[str, tuple[str, ...]] = {
    "trigger": (
        "whitelist",
        "blacklist",
        "require_at_in_group",
        "enable_reply_parse",
        "arbiter",
        "debounce_interval",
    ),
    "delivery": (
        "media_card_enabled",
        "rendered_image_max_size_mib",
        "forward_threshold",
        "audio_to_file",
        "show_download_fail_tip",
    ),
    "network": (
        "proxy",
        "source_max_size",
        "source_max_minute",
        "download_timeout",
        "download_retry_times",
        "common_timeout",
    ),
    "media": (
        "video_compress_enabled",
        "video_compress_max_size_mib",
        "video_to_gif_enabled",
        "video_to_gif_max_seconds",
        "merged_image_split_enabled",
        "merged_image_split_retention_hours",
    ),
    "maintenance": ("clean_cron",),
}


class PluginConfig(ConfigNode):
    trigger: TriggerConfig
    quota: QuotaConfig
    delivery: DeliveryConfig
    network: NetworkConfig
    media: MediaConfig
    maintenance: MaintenanceConfig

    parsers_template: list[dict[str, Any]]

    _plugin_name = "astrbot_plugin_parseharbor"
    _legacy_plugin_names = (
        "astrbot_plugin_super_parser",
        "astrbot_plugin_parser",
    )

    def __init__(self, config: AstrBotConfig, context: Context):
        # 缺少整个字段才初始化；[] 是用户明确删除全部解析器，不能当成首次安装。
        initialize_parser_template = "parsers_template" not in config
        if initialize_parser_template:
            config["parsers_template"] = self.load_parser_template(
                Path(get_astrbot_plugin_path()) / self._plugin_name / "default_template.json"
            )
        elif not isinstance(config["parsers_template"], list):
            raise ValueError("解析器配置格式错误：应为列表。未重置现有配置，请管理员检查配置后重新加载。")
        v2_migrated = self._migrate_v2(config)
        super().__init__(config)
        self.context = context
        self.admins_id = self.context.get_config().get("admins_id", [])

        # ---------- 内置配置 ----------
        # apilmoji 按「地址/表情?style=风格」请求，需要能按表情字符直接返回图片的 CDN。
        self.emoji_cdn = "https://emojicdn.elk.sh"
        self.emoji_style = "facebook"  # 可选：apple、facebook、google、twitter 等

        # ---------- 派生字段 ----------
        self.proxy = self.network.proxy or None
        self.max_duration = self.network.source_max_minute * 60
        self.max_size = self.network.source_max_size * 1024 * 1024
        self.rendered_image_max_bytes = self.delivery.rendered_image_max_size_mib * 1024 * 1024
        self.video_compress_max_bytes = self.media.video_compress_max_size_mib * 1024 * 1024
        self.split_retention_seconds = self.media.merged_image_split_retention_hours * 3600

        tz = context.get_config().get("timezone")
        self.timezone = (
            zoneinfo.ZoneInfo(tz) if tz else zoneinfo.ZoneInfo("Asia/Shanghai")
        )

        # ---------- 路径 ----------
        data_root = Path(get_astrbot_plugin_data_path())
        self.data_dir = data_root / self._plugin_name
        # 更名后优先沿用旧数据目录，保留 Cookies、缓存和拆图恢复清单。
        if not self.data_dir.exists():
            for legacy_name in self._legacy_plugin_names:
                legacy_data_dir = data_root / legacy_name
                if legacy_data_dir.exists():
                    self.data_dir = legacy_data_dir
                    break
        self.plugin_dir = Path(get_astrbot_plugin_path()) / self._plugin_name
        self.cache_dir = self.data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.merge_restore_dir = self.data_dir / "merge_restore"
        self.merge_restore_dir.mkdir(parents=True, exist_ok=True)
        self.cookie_dir = self.data_dir / "cookies"
        self.cookie_dir.mkdir(parents=True, exist_ok=True)
        self.default_template_file = self.plugin_dir / "default_template.json"

        # ---------- Parser ----------
        delivery_migrated = self._migrate_delivery_options(self.parsers_template)
        parser_options_filled = self._fill_missing_parser_options(
            config, self.load_parser_template(self.default_template_file)
        )
        if initialize_parser_template or v2_migrated or delivery_migrated or parser_options_filled:
            self.save_config()

        self.parser = ParserConfig(self.parsers_template)

        self._validate_v2()

    @staticmethod
    def _migrate_v2(config: MutableMapping[str, Any]) -> bool:
        """补齐现有平台节点的选项，不创建缺失的平台节点。全局字段由配置 Schema 补齐默认值。"""
        changed = False
        nodes = config.get("parsers_template")
        if not isinstance(nodes, list):
            return changed
        for node in nodes:
            if not isinstance(node, MutableMapping):
                continue
            for key, value in {"send_card": True, "merge_images": False, "skip_card_for_video": False}.items():
                if key not in node:
                    node[key] = value
                    changed = True
        return changed

    @staticmethod
    def _fill_missing_parser_options(config: MutableMapping[str, Any], defaults: list[dict[str, Any]]) -> bool:
        """只补齐已有平台的字段，不依赖配置页可能丢弃的额外迁移标记。"""
        changed = False
        nodes = config.get("parsers_template", [])
        by_name = {
            node.get("__template_key"): node
            for node in nodes if isinstance(node, MutableMapping)
        }
        for template in defaults:
            name = template["__template_key"]
            if name in by_name:
                for key, value in template.items():
                    if key not in by_name[name]:
                        by_name[name][key] = value
                        changed = True
        return changed

    @staticmethod
    def _migrate_delivery_options(nodes: list[dict[str, Any]]) -> bool:
        """将旧全文/媒体开关拆分；已有独立选择优先，且不补回已删除平台。"""
        changed = False
        for node in nodes:
            if not isinstance(node, MutableMapping):
                continue
            legacy = node.get("send_full_content", True)
            for key in ("send_text", "send_media"):
                if key not in node:
                    node[key] = legacy
                    changed = True
            if "send_full_content" in node:
                del node["send_full_content"]
                changed = True
        return changed

    def _validate_v2(self) -> None:
        media = self.media
        if type(media.video_to_gif_enabled) is not bool:
            raise ValueError("“允许 /转gif”必须为开关")
        if type(media.video_to_gif_max_seconds) is not int or not 1 <= media.video_to_gif_max_seconds <= 120:
            raise ValueError("“转 GIF 最长时长（秒）”必须在 1 到 120 之间")
        if not 1 <= self.delivery.rendered_image_max_size_mib <= 100:
            raise ValueError("“卡片图片最大大小（MiB）”必须在 1 到 100 之间")
        # 压缩上限只在开启视频压缩时参与校验，关闭时不应阻止插件加载。
        if media.video_compress_enabled:
            if not 1 <= media.video_compress_max_size_mib <= 500:
                raise ValueError("“压缩后视频最大大小（MiB）”必须在 1 到 500 之间")
            if media.video_compress_max_size_mib >= self.network.source_max_size:
                raise ValueError(
                    "“压缩后视频最大大小”必须小于“资源最大大小”，否则源视频会在压缩前被下载限制拦截"
                )
        if not 1 <= media.merged_image_split_retention_hours <= 168:
            raise ValueError("“拆图保留时间（小时）”必须在 1 到 168 之间")
        quota_limits = {
            "hourly_limit": "每小时解析次数上限",
            "daily_limit": "每天解析次数上限",
            "weekly_limit": "每周解析次数上限",
            "monthly_limit": "每月解析次数上限",
        }
        for key, label in quota_limits.items():
            value = getattr(self.quota, key)
            if type(value) is not int:
                raise ValueError(f"“{label}”必须为整数")
            if value < 0:
                raise ValueError(f"“{label}”不能小于 0")
        enabled = set(self.parser.enabled_platforms())
        for item in self.parser:
            # 单个平台没有任何输出时只提示该平台，不影响其他平台加载。
            if item.name in enabled and not (item.send_card or item.send_text or item.send_media):
                logger.warning(
                    f"[config] 解析器 {item.name} 的“发送卡片”“单独发送正文”“发送媒体”均已关闭，该平台链接会提示配置错误"
                )

    @staticmethod
    def load_parser_template(file: Path) -> list[dict[str, Any]]:
        try:
            with file.open(encoding="utf-8-sig") as f:
                template = json.loads(f.read())
                logger.info(f"[parser] 加载模板成功: {file}")
                return template
        except Exception as e:
            logger.error(f"[parser] 加载模板失败: {e}")
            return []

    def add_blacklist(self, umo: str):
        if umo not in self.trigger.blacklist:
            self.trigger.blacklist.append(umo)
            self.save_config()

    def remove_blacklist(self, umo: str):
        if umo in self.trigger.blacklist:
            self.trigger.blacklist.remove(umo)
            self.save_config()


def migrate_config_file(plugin_dir: Path) -> None:
    """把旧版平铺配置迁移到分组结构。

    AstrBot 按 Schema 加载配置时会删除 Schema 中不存在的键，因此必须在插件导入阶段、
    AstrBot 读取配置文件之前完成迁移。新配置文件不存在时，从旧插件 ID 的配置文件继承。
    """
    config_dir = Path(get_astrbot_config_path())
    config_file = config_dir / f"{plugin_dir.name}_config.json"
    source_file = config_file
    if not config_file.exists():
        legacy_files = [
            config_dir / f"{name}_config.json"
            for name in PluginConfig._legacy_plugin_names
            if name != plugin_dir.name
        ]
        source_file = next((path for path in legacy_files if path.exists()), None)
        if source_file is None:
            return

    data = json.loads(source_file.read_text(encoding="utf-8-sig"))
    changed = source_file != config_file
    for group_key, keys in CONFIG_GROUP_KEYS.items():
        group = data.get(group_key)
        if not isinstance(group, dict):
            group = {}
        moved = False
        for key in keys:
            if key in data:
                # 两处都有时以分组内的值为准。
                group.setdefault(key, data.pop(key))
                moved = True
        if moved:
            data[group_key] = group
            changed = True
    if not changed:
        return

    # 与 AstrBot 一致：先写临时文件，再原子替换，避免中途失败留下半个配置文件。
    fd, temp_path = tempfile.mkstemp(dir=config_dir, prefix=f".{config_file.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(temp_path, config_file)
    except BaseException:
        Path(temp_path).unlink(missing_ok=True)
        raise
    logger.info(f"[config] 已将 {source_file.name} 迁移为分组配置: {config_file.name}")
