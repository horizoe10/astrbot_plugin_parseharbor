"""会话内引用的视频定位，不猜测其它会话或未提供的消息。"""

import time
from collections import OrderedDict

from astrbot.core.message.components import File, Video

from .video_to_gif import VideoGifError


VIDEO_EXTENSIONS = (".mp4", ".webm", ".mkv", ".mov", ".avi", ".flv", ".m4v", ".mpeg", ".mpg", ".ts")


def video_sources(chain) -> list[str]:
    if len(chain or []) > 64:
        raise VideoGifError("引用消息过于复杂，未转换视频。请单独引用一个视频消息。")
    candidates = []
    for component in chain or []:
        if isinstance(component, File):
            if not str(getattr(component, "name", "")).lower().endswith(VIDEO_EXTENSIONS):
                continue
            fields = ("url", "file_")  # File.file 属性可能同步下载，不能调用。
        elif isinstance(component, Video):
            fields = ("url", "path", "file")
        else:
            continue
        for field in fields:
            value = getattr(component, field, None)
            if isinstance(value, str) and value and not value.startswith(("base64://", "data:")):
                if len(value) > 8192:
                    raise VideoGifError("引用媒体地址过长，未转换视频。请重新上传视频。")
                from pathlib import Path
                if value.startswith(("https://", "http://", "file://")) or Path(value).is_absolute():
                    candidates.append(value)
                    break
        else:
            raise VideoGifError("引用只有视频标识，没有可下载的文件地址。请重新上传视频再引用。")
    return list(dict.fromkeys(candidates))


class QuotedVideoStore:
    """只记录宿主已经交给插件的消息及成功发送回执，重启后不保留。"""

    def __init__(self):
        self._entries = OrderedDict()

    def remember(self, scope: str, message_id, sources: list[str]) -> None:
        if not message_id or not sources:
            return
        key = (scope, str(message_id))
        self._entries[key] = (time.monotonic(), tuple(sources))
        self._entries.move_to_end(key)
        self._prune()

    def _prune(self):
        now = time.monotonic()
        while self._entries:
            first = next(iter(self._entries))
            if len(self._entries) <= 256 and now - self._entries[first][0] <= 3600:
                break
            self._entries.popitem(last=False)

    def lookup(self, scope: str, message_id) -> list[str]:
        self._prune()
        entry = self._entries.get((scope, str(message_id)))
        return list(entry[1]) if entry else []

    def remember_sent(self, scope: str, receipt, component) -> None:
        if not isinstance(component, Video):
            return
        if isinstance(receipt, dict):
            payload = receipt.get("data") if isinstance(receipt.get("data"), dict) else receipt
            message_id = payload.get("message_id") or payload.get("id")
        else:
            message_id = getattr(receipt, "message_id", None) or getattr(receipt, "id", None)
        self.remember(scope, message_id, video_sources([component]))
