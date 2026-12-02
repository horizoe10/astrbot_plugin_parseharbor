"""引用视频的有界下载和完整时长 GIF 转换。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import socket
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
from PIL import Image

from .video_compressor import VideoCompressor, VideoCompressionError


class VideoGifError(Exception):
    """只包含允许发给用户的固定提示，不包含资源地址或底层工具输出。"""


class PublicMediaResolver(AbstractResolver):
    """在实际连接使用的 DNS 结果上拒绝内网地址。"""

    def __init__(self):
        self.delegate = DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await self.delegate.resolve(host, port, family)
        if not records or any(not ipaddress.ip_address(item["host"]).is_global for item in records):
            raise VideoGifError("视频地址指向非公网服务，已停止下载。请直接上传视频后重新引用。")
        return records

    async def close(self):
        await self.delegate.close()


def validate_media_url(url: str) -> None:
    try:
        parsed = urlparse(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.port not in {None, 80, 443}):
            raise ValueError
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            if parsed.hostname.lower() == "localhost" or parsed.hostname.lower().endswith(".localhost"):
                raise ValueError
        else:
            if not address.is_global:
                raise ValueError
    except ValueError as exc:
        raise VideoGifError("视频地址未通过安全检查，已停止下载。请直接上传视频后重新引用。") from exc


class VideoToGif:
    def __init__(self, config):
        self.cfg = config
        # 与视频压缩可共享同一个锁，由插件注入；命令层同时拒绝排队堆积。
        self.lock = asyncio.Lock()

    async def acquire_source(self, value: str, workspace: Path, local_roots: tuple[Path, ...]) -> Path:
        target = workspace / "source.video"
        parsed = urlparse(value)
        if parsed.scheme in {"http", "https"}:
            await self._download(value, target)
        else:
            if parsed.scheme == "file":
                if parsed.netloc not in {"", "localhost"}:
                    raise VideoGifError("无法读取远程文件路径。请上传视频后重新引用。")
                value = unquote(parsed.path)
                if len(value) > 2 and value[0] == "/" and value[2] == ":":
                    value = value[1:]
            path = Path(value)
            if not path.is_absolute():
                raise VideoGifError("引用只有视频标识，没有可读取的文件。请重新上传视频并引用它。")
            path = path.resolve()
            if not any(path.is_relative_to(root.resolve()) for root in local_roots):
                raise VideoGifError("引用视频不在允许的媒体目录中。请重新上传视频后引用。")
            if not path.is_file():
                raise VideoGifError("引用的视频已过期或被清理。请重新上传或解析视频后再试。")
            # 逐块复制且累计限额；不覆盖、不删除引用的原文件。
            with path.open("rb") as source, target.open("xb") as dest:
                total = 0
                while chunk := source.read(64 * 1024):
                    total += len(chunk)
                    if total > self.cfg.max_size:
                        raise VideoGifError("视频超过“资源最大大小”，已停止转换。请上传更小的视频。")
                    dest.write(chunk)
                    await asyncio.sleep(0)
        if not target.is_file() or target.stat().st_size == 0:
            raise VideoGifError("引用的视频文件为空，已停止转换。请重新上传视频。")
        return target

    async def _download(self, url: str, target: Path) -> None:
        resolver = PublicMediaResolver()
        try:
            connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False)
            async with aiohttp.ClientSession(connector=connector, trust_env=False,
                                            timeout=aiohttp.ClientTimeout(total=self.cfg.network.download_timeout)) as session:
                current = url
                for _ in range(6):
                    validate_media_url(current)
                    async with session.get(current, allow_redirects=False) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                break
                            current = urljoin(current, location)
                            continue
                        if response.status >= 400:
                            raise VideoGifError("引用视频下载失败，链接可能已过期或需要登录。请重新上传视频。")
                        if response.content_length and response.content_length > self.cfg.max_size:
                            raise VideoGifError("视频超过“资源最大大小”，已停止下载。请上传更小的视频。")
                        total = 0
                        with target.open("xb") as stream:
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                total += len(chunk)
                                if total > self.cfg.max_size:
                                    raise VideoGifError("视频超过“资源最大大小”，已停止下载。请上传更小的视频。")
                                stream.write(chunk)
                        return
            raise VideoGifError("视频重定向次数过多或目标无效，已停止下载。请重新上传视频。")
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise VideoGifError("视频下载失败或超时，已停止转换。请稍后重试或重新上传视频。") from exc
        finally:
            await resolver.close()

    @staticmethod
    def _format(source: Path) -> str:
        with source.open("rb") as stream:
            head = stream.read(512)
        if len(head) >= 12 and head[4:8] == b"ftyp":
            return "mov"
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            return "matroska"
        if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
            return "avi"
        if head.startswith(b"FLV"):
            return "flv"
        if head.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
            return "mpeg"
        if len(head) > 376 and head[0] == head[188] == head[376] == 0x47:
            return "mpegts"
        raise VideoGifError("引用文件不是支持的视频容器，已停止转换。请上传 MP4、WebM、MKV、AVI 或 FLV 视频。")

    @staticmethod
    async def _run(command: list[str], timeout: float) -> bytes:
        try:
            return await VideoCompressor._run(command, timeout)
        except FileNotFoundError as exc:
            raise VideoGifError("转换工具不可用。请管理员安装并配置 FFmpeg 和 ffprobe 后重试。") from exc
        except (OSError, VideoCompressionError, TimeoutError) as exc:
            raise VideoGifError("视频解码或转换失败，已停止处理。请换一个可播放的短视频重试。") from exc

    async def convert(self, source: Path, workspace: Path) -> Path:
        fmt = self._format(source)
        input_args = ["-protocol_whitelist", "file", "-f", fmt, "-i", str(source)]
        raw = await self._run(["ffprobe", "-v", "error", *input_args,
                               "-show_entries", "stream=codec_type,width,height,duration:format=duration", "-of", "json"], 30)
        try:
            probe = json.loads(raw)
            stream = next(item for item in probe["streams"] if item.get("codec_type") == "video")
            duration = float(probe.get("format", {}).get("duration") or stream.get("duration") or 0)
            width, height = int(stream["width"]), int(stream["height"])
        except (ValueError, TypeError, KeyError, StopIteration) as exc:
            raise VideoGifError("无法确认视频画面或时长，已停止转换。请换一个可播放的短视频。") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise VideoGifError("视频时长无效，已停止转换。请换一个可播放的短视频。")
        limit = min(self.cfg.media.video_to_gif_max_seconds, self.cfg.max_duration)
        if duration > limit:
            raise VideoGifError(f"视频超过当前 {limit} 秒的转换上限，未截断原视频。请先剪短后重新引用。")
        if width <= 0 or height <= 0 or width * height > 16_777_216:
            raise VideoGifError("视频分辨率超过安全范围，已停止转换。请降低分辨率后重试。")
        target = int(self.cfg.rendered_image_max_bytes * .95)
        for index, (size, fps, colors) in enumerate(((640, 15, 128), (480, 12, 96), (360, 10, 64), (240, 8, 48))):
            output = workspace / f"converted_{index}.gif"
            graph = (
                f"[0:v:0]fps={fps},scale=w='min({size},iw)':h='min({size},ih)':force_original_aspect_ratio=decrease:flags=lanczos,"
                f"split[a][b];[a]palettegen=max_colors={colors}:stats_mode=diff[p];"
                "[b][p]paletteuse=dither=bayer:bayer_scale=3[out]"
            )
            await self._run(["ffmpeg", "-nostdin", "-v", "error", "-y", *input_args,
                             "-filter_complex_threads", "1", "-filter_complex", graph, "-map", "[out]",
                             "-an", "-sn", "-dn", "-loop", "0", "-fs", str(target + 65536), str(output)], 120)
            if not output.exists() or output.stat().st_size > target:
                output.unlink(missing_ok=True)
                continue
            try:
                check = asyncio.create_task(asyncio.to_thread(self._validate_gif, output, duration, fps))
                try:
                    await asyncio.shield(check)
                except asyncio.CancelledError:
                    # Windows 删除目录前等解码线程释放文件句柄。
                    await asyncio.gather(check, return_exceptions=True)
                    raise
            except (ValueError, OSError, EOFError):
                output.unlink(missing_ok=True)
                continue
            return output
        raise VideoGifError("已尝试降低尺寸、帧率和颜色数，仍无法生成大小合规的完整动画。未发送超限或截断的文件，请缩短视频后重试。")

    @staticmethod
    def _validate_gif(path: Path, duration: float, fps: int) -> None:
        with Image.open(path) as image:
            if image.format != "GIF" or image.n_frames < 2:
                raise ValueError("not animated GIF")
            elapsed = 0
            for frame in range(image.n_frames):
                image.seek(frame)
                image.load()
                elapsed += image.info.get("duration", 0) / 1000
            # -fs 输出若被截短不可当作成功；保留帧率采样的正常误差。
            if abs(elapsed - duration) > max(.3, 2 / fps):
                raise ValueError("incomplete animation duration")
