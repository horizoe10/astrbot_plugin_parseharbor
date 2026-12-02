from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from PIL import Image, ImageSequence


class GifCompressionError(RuntimeError):
    pass


class GifCompressor:
    def __init__(self, cache_dir: Path, max_bytes: int):
        self.cache_dir = cache_dir
        self.max_bytes = max_bytes
        self.safe_bytes = int(max_bytes * 0.95)
        self._semaphore = asyncio.Semaphore(1)

    @staticmethod
    def is_animated_gif(path: Path) -> bool:
        try:
            with Image.open(path) as image:
                return image.format == "GIF" and int(getattr(image, "n_frames", 1)) > 1
        except Exception:
            return False

    async def prepare(self, path: Path) -> Path:
        if not self.is_animated_gif(path):
            return path
        if path.stat().st_size <= self.safe_bytes:
            return path
        async with self._semaphore:
            result = await asyncio.to_thread(self._compress, path)
        if result is None:
            raise GifCompressionError("保持 GIF 动画的分档压缩后仍超过图片大小限制")
        return result

    def _compress(self, path: Path) -> Path | None:
        for scale, step, colors in ((0.85, 1, 128), (0.7, 2, 96), (0.55, 3, 64), (0.4, 4, 48)):
            output = self.cache_dir / f"gif_{uuid.uuid4().hex}.gif"
            with Image.open(path) as source:
                durations = []
                frames = []
                for index, frame in enumerate(ImageSequence.Iterator(source)):
                    if index % step:
                        continue
                    size = (max(1, int(frame.width * scale)), max(1, int(frame.height * scale)))
                    converted = frame.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
                    frames.append(converted.convert("P", palette=Image.Palette.ADAPTIVE, colors=colors))
                    durations.append(int(frame.info.get("duration", source.info.get("duration", 100))) * step)
                if len(frames) < 2:
                    continue
                frames[0].save(output, save_all=True, append_images=frames[1:], duration=durations, loop=source.info.get("loop", 0), optimize=True, disposal=2)
            if output.stat().st_size <= self.safe_bytes and self.is_animated_gif(output):
                return output
            output.unlink(missing_ok=True)
        return None
