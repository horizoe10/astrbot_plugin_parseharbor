from __future__ import annotations

import asyncio
import json
import os
import uuid
import math
from pathlib import Path


class VideoCompressionError(RuntimeError):
    pass


class VideoCompressor:
    def __init__(self, cache_dir: Path, max_bytes: int):
        self.cache_dir = cache_dir
        self.max_bytes = max_bytes
        self.safe_bytes = int(max_bytes * 0.95)
        self._semaphore = asyncio.Semaphore(1)

    async def prepare(self, source: Path) -> Path:
        if source.stat().st_size <= self.max_bytes:
            return source
        async with self._semaphore:
            try:
                probe = await self._probe(source)
            except (OSError, ValueError, TimeoutError) as exc:
                raise VideoCompressionError("无法读取视频信息，请检查 ffprobe") from exc
            if not any(stream.get("codec_type") == "video" for stream in probe.get("streams", [])):
                raise VideoCompressionError("ffprobe 未识别到真实视频流")
            duration = float(probe.get("format", {}).get("duration") or 0)
            if not math.isfinite(duration) or duration <= 0:
                raise VideoCompressionError("ffprobe 未返回有效视频时长")
            for height in (720, 540, 360):
                try:
                    output = await self._two_pass(source, duration, height)
                except (OSError, ValueError, TimeoutError) as exc:
                    raise VideoCompressionError("视频编码失败，请检查 FFmpeg") from exc
                if 0 < output.stat().st_size <= self.max_bytes:
                    return output
                output.unlink(missing_ok=True)
        raise VideoCompressionError("两遍压缩及分辨率阶梯完成后仍超过大小限制")

    async def _probe(self, source: Path) -> dict:
        stdout = await self._run([
            "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(source),
        ], 30)
        return json.loads(stdout)

    @staticmethod
    async def _run(command: list[str], timeout: float) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout)
            if proc.returncode != 0:
                raise VideoCompressionError(f"媒体工具退出码 {proc.returncode}")
            return stdout
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def _two_pass(self, source: Path, duration: float, height: int) -> Path:
        job = uuid.uuid4().hex
        output = self.cache_dir / f"video_{job}_{height}.mp4"
        passlog = self.cache_dir / f"ffpass_{job}"
        audio_kbps = 96
        video_kbps = max(120, int((self.safe_bytes * 8 / duration) / 1000 - audio_kbps))
        common = ["-map", "0:v:0", "-vf", f"scale=-2:'trunc(min({height},ih)/2)*2'", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-b:v", f"{video_kbps}k", "-preset", "medium", "-passlogfile", str(passlog)]
        first = ["ffmpeg", "-y", "-i", str(source), *common, "-pass", "1", "-an", "-f", "null", os.devnull]
        second = ["ffmpeg", "-y", "-i", str(source), *common, "-map", "0:a:0?", "-pass", "2", "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-movflags", "+faststart", str(output)]
        completed = False
        try:
            for command in (first, second):
                await self._run(command, min(3600, max(120, duration * 10)))
            completed = True
            return output
        finally:
            if not completed:
                output.unlink(missing_ok=True)
            for path in self.cache_dir.glob(f"{passlog.name}*"):
                path.unlink(missing_ok=True)
