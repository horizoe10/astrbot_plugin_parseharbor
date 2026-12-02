from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import time
import uuid
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from PIL import Image

from .image_packer import PackedPage


@dataclass(frozen=True, slots=True)
class RestoreMatch:
    originals: tuple[Path, ...]
    expected: int


class CompositeManifestStore:
    VERSION = 1
    MAX_STORE_BYTES = 2 * 1024 * 1024 * 1024

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.manifests = self.root / "manifests"
        self.objects = self.root / "objects"
        self.quarantine = self.root / "quarantine"
        for directory in (self.manifests, self.objects, self.quarantine):
            directory.mkdir(parents=True, exist_ok=True)
        self.secret_file = self.root / ".scope_key"
        if not self.secret_file.exists():
            temp = self.secret_file.with_suffix(".tmp")
            temp.write_bytes(secrets.token_bytes(32))
            os.replace(temp, self.secret_file)
        self._secret = self.secret_file.read_bytes()

    def _scope(self, origin: str) -> str:
        return hmac.new(self._secret, origin.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _image_fingerprints(path: Path) -> tuple[str, str]:
        with Image.open(path) as source:
            image = source.convert("RGB")
            pixels = image.tobytes()
            pixel_sha = hashlib.sha256(
                f"{image.width}x{image.height}:RGB:".encode() + pixels
            ).hexdigest()
            small = image.resize((16, 16), Image.Resampling.LANCZOS).convert("L")
            values = list(small.getdata())
            mean = sum(values) / len(values)
            perceptual = "".join("1" if value >= mean else "0" for value in values)
            return pixel_sha, f"ahash16:{int(perceptual, 2):064x}"

    def commit_page(self, origin: str, platform: str, page: PackedPage, retention_seconds: int) -> None:
        self.clean_expired()
        current_bytes = sum(path.stat().st_size for path in self.objects.glob("*/*") if path.is_file())
        required = sum(path.stat().st_size for path in page.originals)
        if current_bytes + required > self.MAX_STORE_BYTES:
            raise OSError("合成图恢复库空间配额不足")
        originals = []
        for order, source in enumerate(page.originals):
            sha = self._hash(source)
            target = self.objects / sha[:2] / sha
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                shutil.copyfile(source, temporary)
                os.replace(temporary, target)
            mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
            originals.append({"order": order, "sha256": sha, "mime": mime, "bytes": source.stat().st_size, "path": f"objects/{sha[:2]}/{sha}"})
        now = int(time.time())
        pixel_sha, perceptual = self._image_fingerprints(page.path)
        payload = {
            "version": self.VERSION,
            "scope_hmac": self._scope(origin),
            "platform": platform,
            "created_at": now,
            "expires_at": now + retention_seconds,
            "composite_sha256": page.sha256,
            "composite_pixel_sha256": pixel_sha,
            "composite_perceptual_hash": perceptual,
            "originals": originals,
        }
        target = self.manifests / f"{uuid.uuid4().hex}.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, target)

    def resolve(self, origin: str, composite: Path) -> RestoreMatch:
        wanted = self._hash(composite)
        try:
            wanted_pixel, wanted_perceptual = self._image_fingerprints(composite)
        except Exception as exc:
            raise LookupError("引用图片不可解码") from exc
        scope = self._scope(origin)
        # 同一链接重复解析会登记多份相同的清单；原图序列相同就视为同一张图，取最新一份。
        matches: dict[tuple[str, ...], tuple[int, RestoreMatch]] = {}
        for manifest in self.manifests.glob("*.json"):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if data.get("version") != self.VERSION or data.get("scope_hmac") != scope:
                    continue
                if int(data.get("expires_at", 0)) < int(time.time()):
                    continue
                exact = data.get("composite_sha256") == wanted
                pixel_exact = data.get("composite_pixel_sha256") == wanted_pixel
                # 平均感知哈希相同不证明图片相同，不能作为恢复授权依据。
                if not (exact or pixel_exact):
                    continue
                paths = []
                for item in data["originals"]:
                    path = (self.root / item["path"]).resolve()
                    path.relative_to(self.root)
                    if path.is_file() and self._hash(path) == item["sha256"]:
                        paths.append(path)
                key = tuple(item["sha256"] for item in data["originals"])
                created_at = int(data.get("created_at", 0))
                if key not in matches or created_at >= matches[key][0]:
                    matches[key] = (created_at, RestoreMatch(tuple(paths), len(data["originals"])))
            except Exception:
                continue
        if len(matches) != 1:
            raise LookupError("引用内容没有唯一匹配的同会话、未过期合成图")
        return next(iter(matches.values()))[1]

    def clean_expired(self) -> None:
        now = int(time.time())
        reachable: set[str] = set()
        for manifest in self.manifests.glob("*.json"):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if data.get("version") != self.VERSION or int(data.get("expires_at", 0)) < now:
                    manifest.unlink(missing_ok=True)
                    continue
                reachable.update(item["sha256"] for item in data.get("originals", []))
            except Exception:
                manifest.replace(self.quarantine / manifest.name)
        for obj in self.objects.glob("*/*"):
            if obj.name not in reachable:
                obj.unlink(missing_ok=True)
