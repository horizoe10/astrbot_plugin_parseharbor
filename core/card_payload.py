from __future__ import annotations

import re
from collections import deque
from typing import Any

from .utils import extract_json_url

URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")
ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:BV[0-9A-Za-z]{10}|av\d{6,})(?![A-Za-z0-9])")


class CardPayloadExtractor:
    """受限读取平台卡片，避免任意对象无界递归。"""

    MAX_DEPTH = 8
    MAX_NODES = 500
    MAX_STRING = 8192
    MAX_TOTAL_STRING = 65536

    @classmethod
    def extract_standard_json(cls, data: dict | str) -> str | None:
        return extract_json_url(data)

    @classmethod
    def extract_qq_raw(cls, payload: Any) -> str | None:
        queue = deque([(payload, 0)])
        seen: set[int] = set()
        strings: list[str] = []
        total = 0
        nodes = 0
        while queue and nodes < cls.MAX_NODES:
            value, depth = queue.popleft()
            nodes += 1
            if depth > cls.MAX_DEPTH:
                continue
            if isinstance(value, str):
                text = value[: cls.MAX_STRING]
                total += len(text)
                if total > cls.MAX_TOTAL_STRING:
                    break
                strings.append(text)
                continue
            if isinstance(value, (dict, list, tuple)):
                identity = id(value)
                if identity in seen:
                    continue
                seen.add(identity)
                children = value.values() if isinstance(value, dict) else value
                queue.extend((child, depth + 1) for child in children)
        for text in strings:
            match = URL_RE.search(text.replace("\\/", "/"))
            if match:
                return match.group(0)
        for text in strings:
            match = ID_RE.search(text)
            if match:
                return match.group(0)
        return None

    @staticmethod
    def is_weibo_miniapp(data: Any) -> bool:
        text = str(data).lower()[:65536]
        return ("weibo" in text or "微博" in text) and any(
            marker in text for marker in ("miniapp", "ark", "msg_elements")
        )

    @classmethod
    def extract_bilibili_title(cls, data: Any) -> str | None:
        """只从明确 B站卡片的常见标题字段取候选，不做模糊全文猜测。"""
        if "bilibili" not in str(data).lower()[:65536] and "哔哩哔哩" not in str(data)[:65536]:
            return None
        queue = deque([(data, 0)])
        seen: set[int] = set()
        while queue:
            value, depth = queue.popleft()
            if depth > cls.MAX_DEPTH:
                continue
            if isinstance(value, dict):
                if id(value) in seen:
                    continue
                seen.add(id(value))
                for key in ("title", "desc", "description"):
                    title = value.get(key)
                    if isinstance(title, str) and 1 < len(title.strip()) <= 200:
                        return title.strip()
                queue.extend((child, depth + 1) for child in value.values())
            elif isinstance(value, (list, tuple)):
                queue.extend((child, depth + 1) for child in value)
        return None
