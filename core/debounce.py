# debounce.py

import time

from .config import PluginConfig


class Debouncer:
    """
    会话级防抖器
    - 支持 link 防抖
    - 支持 resource_id 防抖
    """

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.interval = self.cfg.trigger.debounce_interval
        self._cache: dict[str, dict[str, float]] = {}  # {session: {key: ts}}
        self._inflight: set[tuple[str, str]] = set()

    def _hit(self, session: str, key: str) -> bool:
        # 禁用
        if self.interval <= 0:
            return False

        now = time.monotonic()
        bucket = self._cache.setdefault(session, {})

        # 1. 清理过期
        expire = now - self.interval
        for k, ts in list(bucket.items()):
            if ts < expire:
                bucket.pop(k, None)

        # 2. 命中判断
        if key in bucket or (session, key) in self._inflight:
            return True

        # 只占用处理中租约；成功后才记录防抖时间，失败立即可重试。
        self._inflight.add((session, key))
        return False

    def _finish(self, session: str, key: str, success: bool) -> None:
        self._inflight.discard((session, key))
        if success and self.interval > 0:
            self._cache.setdefault(session, {})[key] = time.monotonic()

    def finish_link(self, session: str, link: str, success: bool) -> None:
        self._finish(session, f"link:{link}", success)

    def finish_resource(self, session: str, resource_id: str, success: bool) -> None:
        self._finish(session, f"res:{resource_id}", success)

    def hit_link(self, session: str, link: str) -> bool:
        """基于 link 的防抖"""
        return self._hit(session, f"link:{link}")

    def hit_resource(self, session: str, resource_id: str) -> bool:
        """基于资源 ID 的防抖"""
        return self._hit(session, f"res:{resource_id}")
