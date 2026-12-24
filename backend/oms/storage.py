"""Containment-enforced UUID-only local disk storage with atomic writes."""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

_ALLOWED_CATEGORIES = frozenset({"seeds", "tracks", "stems", "peaks", "tmp"})
_ALLOWED_STEM_NAMES = frozenset({"vocals", "drums", "bass", "other"})
_ALLOWED_EXTS = frozenset({".wav", ".mp3", ".peaks.json", ".bin", ".upload"})


class PathTraversalError(ValueError):
    """Raised whenever a path attempts to escape STORAGE_ROOT."""


class StorageManager:
    """Manages UUID-only paths under STORAGE_ROOT with strict `Path.resolve()` containment."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.ensure_layout()

    def ensure_layout(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for category in _ALLOWED_CATEGORIES:
            (self.root / category).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_uuid(value: str, label: str) -> str:
        try:
            parsed = uuid.UUID(str(value))
        except ValueError as exc:
            raise PathTraversalError(f"Invalid UUID for {label}") from exc
        return str(parsed)

    def resolve_safe(self, rel_path: str | Path) -> Path:
        """Resolve a relative storage path and prove it remains strictly inside STORAGE_ROOT."""
        raw = str(rel_path)
        if not raw or "\x00" in raw or raw.startswith("/") or raw.startswith("\\"):
            raise PathTraversalError("Absolute or empty storage path rejected")
        candidate = (self.root / raw).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise PathTraversalError("Storage path escapes STORAGE_ROOT") from exc
        if candidate == self.root:
            raise PathTraversalError("Storage path may not point directly to STORAGE_ROOT")
        return candidate

    def seed_rel_path(self, user_id: str, seed_id: str) -> str:
        u = self._validate_uuid(user_id, "user_id")
        s = self._validate_uuid(seed_id, "seed_id")
        return f"seeds/{u}/{s}.wav"

    def track_rel_path(self, user_id: str, track_id: str, ext: str = ".wav") -> str:
        if ext not in {".wav", ".mp3"}:
            raise ValueError(f"Unsupported track extension: {ext}")
        u = self._validate_uuid(user_id, "user_id")
        t = self._validate_uuid(track_id, "track_id")
        return f"tracks/{u}/{t}{ext}"

    def stem_rel_path(self, user_id: str, track_id: str, stem_name: str) -> str:
        if stem_name not in _ALLOWED_STEM_NAMES:
            raise ValueError(f"Unsupported stem name: {stem_name}")
        u = self._validate_uuid(user_id, "user_id")
        t = self._validate_uuid(track_id, "track_id")
        return f"stems/{u}/{t}/{stem_name}.wav"

    def peaks_rel_path(self, user_id: str, asset_id: str) -> str:
        u = self._validate_uuid(user_id, "user_id")
        a = self._validate_uuid(asset_id, "asset_id")
        return f"peaks/{u}/{a}.peaks.json"

    def job_tmp_dir(self, job_id: str) -> Path:
        j = self._validate_uuid(job_id, "job_id")
        path = self.resolve_safe(f"tmp/{j}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_bytes_atomic(self, rel_path: str, data: bytes) -> tuple[Path, int, str]:
        """Write bytes atomically via temp file + fsync + os.replace; return (path, size, sha256)."""
        dest = self.resolve_safe(rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_name = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
        digest = hashlib.sha256(data).hexdigest()
        try:
            with open(tmp_name, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, dest)
            try:
                os.chmod(dest, 0o640)
            except OSError:
                pass
        finally:
            if tmp_name.exists():
                tmp_name.unlink(missing_ok=True)
        return dest, len(data), digest

    def move_file_atomic(self, src_path: Path, dest_rel_path: str) -> tuple[Path, int, str]:
        """Atomically promote a prepared local file into STORAGE_ROOT and compute SHA-256."""
        dest = self.resolve_safe(dest_rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
        hasher = hashlib.sha256()
        total = 0
        try:
            with open(src_path, "rb") as src_fh, open(tmp_dest, "wb") as dst_fh:
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    dst_fh.write(chunk)
                    total += len(chunk)
                dst_fh.flush()
                os.fsync(dst_fh.fileno())
            os.replace(tmp_dest, dest)
            try:
                os.chmod(dest, 0o640)
            except OSError:
                pass
        finally:
            if tmp_dest.exists():
                tmp_dest.unlink(missing_ok=True)
        return dest, total, hasher.hexdigest()

    def delete_rel_path(self, rel_path: str) -> int:
        """Delete a file strictly inside STORAGE_ROOT; return bytes reclaimed."""
        target = self.resolve_safe(rel_path)
        if not target.exists():
            return 0
        if target.is_dir():
            reclaimed = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
            shutil.rmtree(target, ignore_errors=True)
            return reclaimed
        size = target.stat().st_size
        target.unlink(missing_ok=True)
        return size

    def is_writable(self) -> bool:
        try:
            probe = self.root / f".readyz.{uuid.uuid4().hex}"
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def free_disk_bytes(self) -> int:
        usage = shutil.disk_usage(self.root)
        return int(usage.free)
