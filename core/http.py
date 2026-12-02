"""有界完整读取：不能把 StreamReader.read(n) 的首个分块当成完整响应。"""

from .exception import ParseException


async def read_bounded_response(response, limit: int) -> bytes:
    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(body) + len(chunk) > limit:
            raise ParseException("响应超过大小上限", code="response_too_large")
        body.extend(chunk)
    if not body:
        raise ParseException("响应为空", code="empty_response")
    return bytes(body)
