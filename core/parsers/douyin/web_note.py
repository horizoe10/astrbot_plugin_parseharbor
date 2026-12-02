"""抖音网页版笔记页的匿名访问与动图数据提取。

分享页只返回动图/实况图的静态帧；网页版笔记页在通过 __ac_nonce 匿名校验后，
服务端直出的数据会为每张动图附带对应的视频 ID。
"""

import json
import re
from typing import Any

from ..base import ParseException

_PACE_PUSH = re.compile(r"self\.__pace_f\.push\((\[1,.*?\])\)</script>", re.S)
_MAX_WALK_NODES = 200_000


def _u32(value: int) -> int:
    return value & 0xFFFFFFFF


def _i32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value & 0x80000000 else value


def _hash_xor(text: str, seed: int) -> int:
    value = seed
    for char in text:
        value = _u32((value ^ ord(char)) * 65599)
    return value


def _hash_add(text: str, seed: int) -> int:
    value = seed
    for char in text:
        value = _u32(value * 65599 + ord(char))
    return value


def _encode_char(code: int) -> str:
    if code < 26:
        return chr(code + 65)
    if code < 52:
        return chr(code + 71)
    if code < 62:
        return chr(code - 4)
    return chr(code - 17)


def _encode_number(value: int) -> str:
    value = _u32(value)
    return "".join(_encode_char((value >> shift) & 63) for shift in range(24, -6, -6))


def ac_signature(url: str, nonce: str, user_agent: str, timestamp: int) -> str:
    """根据页面下发的 __ac_nonce 计算 __ac_signature Cookie。"""
    site_hash = _hash_xor(url, _hash_xor(str(timestamp), 0)) % 65521
    mixed = int(
        "10000000110000" + bin(_u32(timestamp ^ (site_hash * 65521)))[2:].zfill(32),
        2,
    )
    seed = _hash_xor(str(mixed), 0)
    high = int(mixed / 4294967296)
    xored = 582085784 ^ mixed
    fingerprint = ((_hash_xor(user_agent, seed) % 65521) << 16) | (
        _hash_xor(nonce, seed) % 65521
    )
    signature = (
        "_02B4Z6wo00f01"
        + _encode_number(mixed >> 2)
        + _encode_number(_i32(_i32(mixed) << 28) | (high >> 4))
        + _encode_number(_i32(high << 26) | (_u32(xored) >> 6))
        + _encode_char(xored & 63)
        + _encode_number(fingerprint >> 2)
        + _encode_number(_i32(fingerprint << 28) | (_u32(524576 ^ mixed) >> 4))
        + _encode_number(site_hash)
    )
    return signature + hex(_hash_add(signature, 0))[2:][-2:]


def _find_detail(data: Any, aweme_id: str) -> dict[str, Any] | None:
    stack = [data]
    visited = 0
    while stack and visited < _MAX_WALK_NODES:
        node = stack.pop()
        visited += 1
        if isinstance(node, dict):
            if node.get("awemeId") == aweme_id and isinstance(node.get("images"), list):
                return node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _image_video_id(image: Any) -> str | None:
    if not isinstance(image, dict):
        return None
    video = image.get("video")
    if not isinstance(video, dict):
        return None
    uri = video.get("uri")
    return uri if isinstance(uri, str) and uri.startswith("v") else None


def extract_image_video_ids(html: str, aweme_id: str) -> list[str | None]:
    """返回每张图片对应的动图视频 ID；静态图片对应 None。"""
    payload_parts: list[str] = []
    for matched in _PACE_PUSH.finditer(html):
        try:
            chunk = json.loads(matched.group(1))
        except ValueError:
            continue
        if len(chunk) > 1 and isinstance(chunk[1], str):
            payload_parts.append(chunk[1])

    marker = f'"awemeId":"{aweme_id}"'
    for row in "".join(payload_parts).split("\n"):
        if marker not in row or '"images"' not in row:
            continue
        _, _, row_body = row.partition(":")
        try:
            data = json.loads(row_body)
        except ValueError:
            continue
        if (detail := _find_detail(data, aweme_id)) is not None:
            return [_image_video_id(image) for image in detail["images"]]

    raise ParseException("web note page has no aweme detail", code="data_changed")

