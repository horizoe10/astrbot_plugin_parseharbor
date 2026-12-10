from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from astrbot.api import logger
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from .config import PluginConfig

# 时段名 -> (配置字段, 提示里的称呼)
PERIODS: dict[str, tuple[str, str]] = {
    "hour": ("hourly_limit", "本小时"),
    "day": ("daily_limit", "今天"),
    "week": ("weekly_limit", "本周"),
    "month": ("monthly_limit", "本月"),
}


class QuotaExceeded(Exception):
    """用户在某个时段的解析次数已用完。notice 为 None 表示这个时段已经提示过。"""

    def __init__(self, notice: str | None):
        super().__init__(notice or "解析次数已用完")
        self.notice = notice


@dataclass(frozen=True)
class QuotaTicket:
    """一次已计数的解析，release 时按记录的时段撤销。"""

    user: str
    period_keys: dict[str, str]


class ParseQuota:
    """按用户、按自然时段（小时、天、ISO 周、月）统计解析次数。

    reserve 在同步代码里完成检查和计数，中间没有 await，并发的解析请求不会同时越过上限。
    """

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.file = config.data_dir / "parse_quota.json"
        # {用户键: {时段名: [时段标识, 次数]}}
        self._usage: dict[str, dict[str, list]] = self._load()
        # {用户键: (时段名, 时段标识)}，记录已经提示过的被卡住时段，只保存在内存里。
        self._notified: dict[str, tuple[str, str]] = {}

    def now(self) -> datetime:
        return datetime.now(self.cfg.timezone)

    @staticmethod
    def period_keys(now: datetime) -> dict[str, str]:
        iso_year, iso_week, _ = now.isocalendar()
        return {
            "hour": now.strftime("%Y-%m-%dT%H"),
            "day": now.strftime("%Y-%m-%d"),
            "week": f"{iso_year}-W{iso_week:02d}",
            "month": now.strftime("%Y-%m"),
        }

    @staticmethod
    def reset_time(period: str, now: datetime) -> datetime:
        """时段结束、次数恢复的时间。"""
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "hour":
            return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        if period == "day":
            return midnight + timedelta(days=1)
        if period == "week":
            return midnight + timedelta(days=7 - now.weekday())
        if now.month == 12:
            return midnight.replace(year=now.year + 1, month=1, day=1)
        return midnight.replace(month=now.month + 1, day=1)

    @staticmethod
    def _reset_text(period: str, now: datetime, reset: datetime) -> str:
        if period == "hour":
            return "明天 0:00" if reset.date() != now.date() else f"{reset:%H}:00"
        return {"day": "明天 0 点", "week": "下周一 0 点", "month": "下月 1 日 0 点"}[period]

    @staticmethod
    def user_key(event: AstrMessageEvent) -> str:
        return f"{event.get_platform_id()}:{event.get_sender_id()}"

    def _is_exempt(self, event: AstrMessageEvent) -> bool:
        """限额关闭、用户在限额白名单里或管理员豁免时不计数。白名单可以填 UID，也可以填“平台:UID”"""
        quota = self.cfg.quota
        if not quota.enabled:
            return True
        exempt_users = {str(user).strip() for user in quota.exempt_users or []}
        if {str(event.get_sender_id()).strip(), self.user_key(event)} & exempt_users:
            return True
        return bool(quota.exempt_admins) and event.is_admin()

    def reserve(self, event: AstrMessageEvent) -> QuotaTicket | None:
        """检查限额并计数一次。不受限额约束时返回 None；任一时段已满时抛出 QuotaExceeded。"""
        if self._is_exempt(event):
            return None
        now = self.now()
        keys = self.period_keys(now)
        user = self.user_key(event)
        usage = self._usage.setdefault(user, {})
        # 时段变了就从 0 开始
        for period, key in keys.items():
            if usage.get(period, [None])[0] != key:
                usage[period] = [key, 0]

        full_periods = []
        for period, (field, _) in PERIODS.items():
            limit = getattr(self.cfg.quota, field)
            if limit > 0 and usage[period][1] >= limit:
                full_periods.append(period)
        if full_periods:
            # 多个时段同时满时，按恢复得最晚的时段提示；恢复时间相同时取更长的时段。
            order = list(PERIODS)
            blocked = max(full_periods, key=lambda period: (self.reset_time(period, now), order.index(period)))
            if self._notified.get(user) == (blocked, keys[blocked]):
                raise QuotaExceeded(None)
            self._notified[user] = (blocked, keys[blocked])
            field, period_name = PERIODS[blocked]
            reset_text = self._reset_text(blocked, now, self.reset_time(blocked, now))
            raise QuotaExceeded(
                f"你{period_name}的解析次数已用完（上限 {getattr(self.cfg.quota, field)} 次），{reset_text}后恢复。"
            )

        for period in PERIODS:
            usage[period][1] += 1
        self._save(keys)
        return QuotaTicket(user, keys)

    def release(self, ticket: QuotaTicket | None) -> None:
        """撤销一次计数，时段已经换了的跳过。"""
        if ticket is None:
            return
        usage = self._usage.get(ticket.user, {})
        changed = False
        for period, key in ticket.period_keys.items():
            entry = usage.get(period)
            if entry and entry[0] == key and entry[1] > 0:
                entry[1] -= 1
                changed = True
        if changed:
            self._save(self.period_keys(self.now()))

    def _load(self) -> dict[str, dict[str, list]]:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:
            logger.warning(f"[quota] 解析限额记录读取失败，从空记录开始: {self.file} {exc}")
            return {}
        if not isinstance(data, dict):
            logger.warning(f"[quota] 解析限额记录格式错误，从空记录开始: {self.file}")
            return {}
        usage: dict[str, dict[str, list]] = {}
        for user, periods in data.items():
            if not isinstance(periods, dict):
                continue
            entries = {
                period: [entry[0], entry[1]]
                for period, entry in periods.items()
                if period in PERIODS
                and isinstance(entry, list)
                and len(entry) == 2
                and isinstance(entry[0], str)
                and type(entry[1]) is int
            }
            if entries:
                usage[str(user)] = entries
        return usage

    def _save(self, current_keys: dict[str, str]) -> None:
        """保存计数，并删掉所有时段都已过期的用户。"""
        expired = [
            user
            for user, periods in self._usage.items()
            if all(entry[0] != current_keys[period] for period, entry in periods.items())
        ]
        for user in expired:
            del self._usage[user]
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            # 先写临时文件，再原子替换，避免中途失败留下半个记录文件。
            fd, temp_path = tempfile.mkstemp(dir=self.file.parent, prefix=f".{self.file.name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self._usage, f, ensure_ascii=False)
                os.replace(temp_path, self.file)
            except BaseException:
                Path(temp_path).unlink(missing_ok=True)
                raise
        except OSError as exc:
            logger.warning(f"[quota] 解析限额记录保存失败，计数仅保留在内存中: {exc}")
