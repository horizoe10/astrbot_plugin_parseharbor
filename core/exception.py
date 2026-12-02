class ParseException(Exception):
    """异常基类"""

    def __init__(self, message: str, *, code: str = "parse_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


def error_diagnostic(exc: Exception) -> str:
    """只输出分类和代码位置，不记录网络 URL、凭据或本机绝对路径。"""
    from pathlib import Path
    parts = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen and len(seen) < 4:
        seen.add(id(current))
        parts.append(type(current).__name__)
        if isinstance(current, ParseException):
            parts.append(f"code={current.code}")
        status = getattr(current, "status", None)
        if isinstance(status, int):
            parts.append(f"http_status={status}")
        tb = current.__traceback__
        locations = []
        while tb is not None:
            locations.append(f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}:{tb.tb_frame.f_code.co_name}")
            tb = tb.tb_next
        parts.extend(locations[-4:])
        current = current.__cause__ or current.__context__
    return " | ".join(parts)


def failure_reason(exc: Exception) -> str:
    reasons = {
        "response_too_large": "平台返回的内容超过下载安全上限",
        "empty_response": "平台返回了空响应",
        "access_limited": "微信要求验证或限制了此次访问，请在微信中确认原文可访问后再试",
        "removed": "原文已删除或不再公开",
        "missing_content": "已读取完整页面，但未找到支持的正文结构，请将链接反馈给管理员",
        "unsupported_page": "这种微信页面暂不支持全文解析，请打开原文查看",
        "invalid_static_data": "页面静态数据格式不受支持，请将链接反馈给管理员",
        "unsafe_target": "链接或重定向目标未通过安全校验",
        "image_invalid": "图片不完整、不可解码或像素超出安全上限",
        "network": "网络请求失败或超时，请稍后重试",
    }
    if isinstance(exc, ParseException):
        return reasons.get(exc.code, "平台返回的内容无法完成解析，请确认原文可访问并将链接反馈给管理员")
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return reasons["network"]
    return "处理过程中遇到异常，请管理员根据同一时间的日志排查"


class TipException(ParseException):
    """提示异常"""

    pass


class DownloadException(ParseException):
    """下载异常"""

    def __init__(self, message: str | None = None):
        super().__init__(message or "媒体下载失败")


class DownloadLimitException(DownloadException):
    """下载超过限制异常"""

    pass


class SizeLimitException(DownloadLimitException):
    """下载大小超过限制异常"""

    def __init__(self):
        super().__init__("媒体大小超过配置限制，取消下载")


class DurationLimitException(DownloadLimitException):
    """下载时长超过限制异常"""

    def __init__(self):
        super().__init__("媒体时长超过配置限制，取消下载")


class ZeroSizeException(DownloadException):
    """下载大小为 0 异常"""

    def __init__(self):
        super().__init__("媒体大小为 0, 取消下载")


class RedirectException(DownloadException):
    """下载重定向异常"""

    def __init__(self):
        super().__init__("媒体链接重定向时出现异常")
