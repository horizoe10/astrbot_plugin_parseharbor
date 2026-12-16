from __future__ import annotations

from dataclasses import dataclass

from .config import PluginConfig


class DeliveryPolicyError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DeliveryPolicy:
    platform: str
    send_card: bool
    send_text: bool
    send_media: bool
    merge_images: bool
    skip_card_for_video: bool
    """视频内容直接发视频，不发卡片。卡片和媒体都开着时才生效"""
    rendered_image_max_bytes: int
    compress_video: bool
    video_max_bytes: int
    split_merged_image: bool
    split_retention_seconds: int


class DeliveryPolicyResolver:
    """v2 唯一发送策略决策点。"""

    def __init__(self, config: PluginConfig):
        self.config = config

    def resolve(self, platform: str) -> DeliveryPolicy:
        try:
            item = getattr(self.config.parser, platform)
        except AttributeError as exc:
            raise DeliveryPolicyError(f"平台 {platform} 没有可用配置") from exc

        send_card = bool(self.config.delivery.media_card_enabled and item.send_card)
        send_text = bool(item.send_text)
        send_media = bool(item.send_media)
        if not (send_card or send_text or send_media):
            raise DeliveryPolicyError(
                "当前没有有效输出；请开启有效的卡片输出、“单独发送正文”或“发送媒体”"
            )

        return DeliveryPolicy(
            platform=platform,
            send_card=send_card,
            send_text=send_text,
            send_media=send_media,
            merge_images=bool(send_media and item.merge_images),
            skip_card_for_video=bool(send_card and send_media and item.skip_card_for_video),
            rendered_image_max_bytes=self.config.rendered_image_max_bytes,
            compress_video=bool(send_media and self.config.media.video_compress_enabled),
            video_max_bytes=self.config.video_compress_max_bytes,
            split_merged_image=bool(
                send_media
                and item.merge_images
                and self.config.media.merged_image_split_enabled
            ),
            split_retention_seconds=self.config.split_retention_seconds,
        )
