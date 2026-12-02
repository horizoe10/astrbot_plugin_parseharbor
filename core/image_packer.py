from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps


@dataclass(frozen=True, slots=True)
class PackedPage:
    path: Path
    originals: tuple[Path, ...]
    byte_size: int
    sha256: str


class ImagePacker:
    """按源图边界打包静态图片；不裁剪正文图片。"""

    MAX_IMAGES_PER_PAGE = 12
    MAX_PIXELS = 80_000_000

    def __init__(self, cache_dir: Path, max_bytes: int):
        self.cache_dir = cache_dir
        self.max_bytes = max_bytes
        self.safe_bytes = int(max_bytes * 0.95)

    @staticmethod
    def is_static(path: Path) -> bool:
        try:
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                return int(getattr(image, "n_frames", 1)) == 1
        except Exception:
            return False

    async def pack(self, paths: list[Path]) -> list[PackedPage]:
        if len(paths) < 2:
            return []
        return await asyncio.to_thread(self._pack_sync, paths)

    def _pack_sync(self, paths: list[Path]) -> list[PackedPage]:
        pages: list[PackedPage] = []
        batch: list[Path] = []
        for path in paths:
            if not self.is_static(path):
                raise ValueError("合并批次包含动图或不可解码图片")
            batch.append(path)
            if len(batch) == self.MAX_IMAGES_PER_PAGE:
                pages.extend(self._encode_partition(batch))
                batch = []
        if batch:
            pages.extend(self._encode_partition(batch))
        return pages

    def _encode_partition(self, paths: list[Path]) -> list[PackedPage]:
        page = self._encode(paths)
        if page.byte_size <= self.max_bytes:
            return [page]
        page.path.unlink(missing_ok=True)
        if len(paths) == 1:
            raise ValueError("单张合成图片无法满足实际字节上限")
        middle = len(paths) // 2
        return self._encode_partition(paths[:middle]) + self._encode_partition(paths[middle:])

    def _encode(self, paths: list[Path]) -> PackedPage:
        opened: list[Image.Image] = []
        try:
            for path in paths:
                with Image.open(path) as source:
                    image = ImageOps.exif_transpose(source).convert("RGBA")
                    image.load()
                    opened.append(image.copy())
            width = max(image.width for image in opened)
            scaled: list[Image.Image] = []
            for image in opened:
                if image.width != width:
                    height = max(1, round(image.height * width / image.width))
                    image = image.resize((width, height), Image.Resampling.LANCZOS)
                scaled.append(image)
            height = sum(image.height for image in scaled)
            if width * height > self.MAX_PIXELS:
                raise ValueError("合成图像素总量超过安全限制")
            canvas = Image.new("RGBA", (width, height), (255, 255, 255, 255))
            y = 0
            for image in scaled:
                canvas.alpha_composite(image, (0, y))
                y += image.height
            output = self.cache_dir / f"merged_{uuid.uuid4().hex}.png"
            canvas.convert("RGB").save(output, format="PNG", optimize=True)
            raw = output.read_bytes()
            return PackedPage(output, tuple(paths), len(raw), hashlib.sha256(raw).hexdigest())
        finally:
            for image in opened:
                image.close()
