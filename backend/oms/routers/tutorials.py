"""In-app Video Tutorials catalog and media streaming router (strict manifest allowlist)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import stat
import unicodedata
from collections import OrderedDict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response

from oms.audio import build_range_audio_response
from oms.auth import AuthContext, get_settings, require_user
from oms.config import Settings
from oms.security import sanitize_untrusted_text

logger = logging.getLogger("oms.tutorials")

router = APIRouter(prefix="/api/tutorials", tags=["tutorials"])

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_SUBJECT_TYPES = frozenset({"self", "licensed", "synthetic"})
_ALLOWED_POSTER_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_ALLOWED_MP4_BRANDS = frozenset({b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"M4A "})
_POSTER_MIME_EXTS: dict[str, frozenset[str]] = {
    "image/png": frozenset({".png"}),
    "image/jpeg": frozenset({".jpg", ".jpeg"}),
    "image/webp": frozenset({".webp"}),
}
_MAX_MANIFEST_BYTES = 512 * 1024
_MAX_MANIFEST_ENTRIES = 100
_MAX_MP4_BYTES = 512 * 1024 * 1024
_MAX_VTT_BYTES = 2 * 1024 * 1024
_MAX_POSTER_BYTES = 10 * 1024 * 1024
_MAX_CHAPTERS = 100
_READ_CHUNK_BYTES = 65536
_MP4_DIGEST_CACHE_MAX = 128
_VTT_DROP_BLOCK_RE = re.compile(r"^(?:STYLE|NOTE|REGION)(?:$|[ \t])", re.IGNORECASE)
_VTT_TIMESTAMP = r"(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}"
_VTT_CUE_SETTING = (
    r"(?:vertical:(?:rl|lr)"
    r"|line:(?:-?[0-9]+(?:\.[0-9]+)?%?)(?:,(?:start|center|end))?"
    r"|position:[0-9]+(?:\.[0-9]+)?%(?:,(?:line-left|center|line-right))?"
    r"|size:[0-9]+(?:\.[0-9]+)?%"
    r"|align:(?:start|center|end|left|right))"
)
_VTT_TIMING_LINE_RE = re.compile(
    rf"^{_VTT_TIMESTAMP}[ \t]+-->[ \t]+{_VTT_TIMESTAMP}(?:[ \t]+{_VTT_CUE_SETTING})*$",
    re.ASCII,
)
_VTT_TAG_RE = re.compile(r"<[^<>]*>")

# Bounded LRU cache mapping (path, st_ino, st_mtime_ns, st_size, expected_sha) -> True
_MP4_DIGEST_CACHE: OrderedDict[tuple[str, int, int, int, str], bool] = OrderedDict()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Non-standard JSON constant rejected: {value!r}")


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _open_regular_nofollow(path: Path, *, max_bytes: int) -> tuple[int, os.stat_result]:
    """Open a regular non-symlink file with O_NOFOLLOW and verify size <= max_bytes."""
    if path.is_symlink():
        raise OSError("Symlink rejected")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Not a regular file")
        if st.st_size < 0 or st.st_size > max_bytes:
            raise OSError("File exceeds allowed size cap")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _read_regular_nofollow_capped(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular non-symlink file completely through an O_NOFOLLOW descriptor with byte cap."""
    fd, _ = _open_regular_nofollow(path, max_bytes=max_bytes)
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, _READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise OSError("File exceeded allowed size cap while reading")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _verify_sha256_bytes(data: bytes, expected_sha: str | None) -> bool:
    if expected_sha is None:
        return True
    actual = hashlib.sha256(data).hexdigest()
    return hmac.compare_digest(actual, expected_sha)


def _verify_mp4_digest_from_fd(
    fd: int,
    *,
    mp4_file: Path,
    st: os.stat_result,
    header: bytes,
    expected_sha: str,
) -> bool:
    """Stream-hash an open MP4 descriptor with bounded LRU caching keyed by file stat + expected digest."""
    cache_key = (str(mp4_file), st.st_ino, st.st_mtime_ns, st.st_size, expected_sha)
    if cache_key in _MP4_DIGEST_CACHE:
        _MP4_DIGEST_CACHE.move_to_end(cache_key)
        return _MP4_DIGEST_CACHE[cache_key]

    hasher = hashlib.sha256()
    hasher.update(header)
    total = len(header)
    while True:
        chunk = os.read(fd, _READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_MP4_BYTES:
            return False
        hasher.update(chunk)

    matched = hmac.compare_digest(hasher.hexdigest(), expected_sha)
    if matched:
        _MP4_DIGEST_CACHE[cache_key] = True
        _MP4_DIGEST_CACHE.move_to_end(cache_key)
        while len(_MP4_DIGEST_CACHE) > _MP4_DIGEST_CACHE_MAX:
            _MP4_DIGEST_CACHE.popitem(last=False)
    return matched


def _strip_vtt_unicode_controls(text: str) -> str:
    """Strip Unicode Cc/Cf/bidi/zero-width/Tag-block chars while preserving newline/CR/tab."""
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\r", "\t"):
            out.append(ch)
            continue
        cp = ord(ch)
        if (
            cp <= 0x1F
            or 0x7F <= cp <= 0x9F
            or cp in (0x0085, 0x2028, 0x2029, 0xFEFF)
            or 0x200B <= cp <= 0x200F
            or 0x202A <= cp <= 0x202E
            or 0x2066 <= cp <= 0x2069
            or 0xE0000 <= cp <= 0xE007F
        ):
            continue
        if unicodedata.category(ch) in ("Cc", "Cf"):
            continue
        out.append(ch)
    return "".join(out)


def _strip_tags_only(text: str) -> str:
    cleaned = text
    for _ in range(10):
        prev = cleaned
        cleaned = _VTT_TAG_RE.sub("", cleaned)
        if cleaned == prev:
            break
    return cleaned


def _strip_angle_tags_iteratively(text: str) -> str:
    return _strip_tags_only(text).replace("<", "").replace(">", "")


def _sanitize_webvtt_bytes(raw_bytes: bytes) -> bytes | None:
    """Strictly validate, strip STYLE/NOTE/REGION/controls/cue markup, and normalize WebVTT captions."""
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None

    if decoded.startswith("\ufeff"):
        decoded = decoded[1:]

    cleaned = _strip_vtt_unicode_controls(decoded)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")

    if not cleaned.startswith("WEBVTT"):
        return None
    if len(cleaned) > 6 and cleaned[6] not in (" ", "\t", "\n"):
        return None

    blocks = re.split(r"\n{2,}", cleaned.strip("\n"))
    if not blocks:
        return None

    header_first_line = blocks[0].split("\n", 1)[0]
    safe_header = _strip_angle_tags_iteratively(header_first_line).strip()
    if not safe_header.startswith("WEBVTT"):
        return None
    if len(safe_header) > 6 and safe_header[6] not in (" ", "\t"):
        safe_header = "WEBVTT"

    output_blocks: list[str] = [safe_header]
    for block in blocks[1:]:
        stripped_block = block.strip("\n")
        if not stripped_block:
            continue
        first_line = stripped_block.split("\n", 1)[0].lstrip(" \t")
        if _VTT_DROP_BLOCK_RE.match(first_line):
            continue

        lines = stripped_block.split("\n")
        line0 = lines[0].strip()
        line1 = lines[1].strip() if len(lines) >= 2 else ""

        if _VTT_TIMING_LINE_RE.fullmatch(line0):
            timing_idx = 0
            timing_line = line0
            cue_id_line: str | None = None
        elif len(lines) >= 2 and "-->" not in line0 and _VTT_TIMING_LINE_RE.fullmatch(line1):
            timing_idx = 1
            timing_line = line1
            cue_id_line = line0
        else:
            continue

        remainder_check = timing_line.replace("-->", "", 1)
        if "<" in remainder_check or ">" in remainder_check:
            continue

        sanitized_lines: list[str] = []
        if cue_id_line is not None:
            cue_id_no_tags = _strip_tags_only(cue_id_line)
            clean_id = cue_id_no_tags.replace("<", "").replace(">", "").strip()
            if (
                "-->" in cue_id_line
                or "-->" in cue_id_no_tags
                or "-->" in clean_id
                or _VTT_DROP_BLOCK_RE.match(clean_id)
            ):
                continue
            if clean_id:
                sanitized_lines.append(clean_id)
        sanitized_lines.append(timing_line)
        payload_lines: list[str] = []
        for payload_line in lines[timing_idx + 1 :]:
            payload_no_tags = _strip_tags_only(payload_line)
            if "-->" in payload_line or "-->" in payload_no_tags:
                continue
            clean_payload = payload_no_tags.replace("<", "").replace(">", "").strip()
            if not clean_payload or "-->" in clean_payload:
                continue
            payload_lines.append(clean_payload)
        if not payload_lines:
            continue
        sanitized_lines.extend(payload_lines)
        output_blocks.append("\n".join(sanitized_lines))

    return ("\n\n".join(output_blocks) + "\n").encode("utf-8")


def _validate_asset_path(
    root_resolved: Path,
    raw_path: Any,
    *,
    allowed_exts: frozenset[str],
) -> Path | None:
    """Validate a manifest-relative asset path against traversal, special chars, symlinks, and extension."""
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip()
    if not cleaned:
        return None
    if (
        cleaned.startswith("/")
        or "\\" in cleaned
        or "\x00" in cleaned
        or ":" in cleaned
        or ".." in cleaned.split("/")
    ):
        return None
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if ".." in cleaned:
        return None

    candidate = root_resolved.joinpath(*parts)
    if candidate.suffix.lower() not in allowed_exts:
        return None

    # Reject symlinks on the target and every parent component up to root_resolved.
    cursor = root_resolved
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None

    try:
        resolved = candidate.resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    return resolved


def _is_existing_regular_file(path: Path) -> bool:
    try:
        if path.is_symlink():
            return False
        st = os.lstat(str(path))
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return False


def _validate_optional_sha256(value: Any) -> tuple[bool, str | None]:
    if value is None:
        return True, None
    if isinstance(value, str) and _SHA256_RE.fullmatch(value):
        return True, value
    return False, None


def _validate_chapters(raw_chapters: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_chapters, list):
        return []
    chapters: list[dict[str, Any]] = []
    for item in raw_chapters[:_MAX_CHAPTERS]:
        if not isinstance(item, dict):
            continue
        raw_title = item.get("title")
        if not isinstance(raw_title, str):
            continue
        title = sanitize_untrusted_text(raw_title, 160)
        if not title:
            continue
        start_sec = item.get("start_sec")
        end_sec = item.get("end_sec")
        if not _is_finite_number(start_sec) or not _is_finite_number(end_sec):
            continue
        start_f = float(start_sec)
        end_f = float(end_sec)
        if start_f < 0.0 or end_f < start_f:
            continue
        chapter: dict[str, Any] = {
            "title": title,
            "start_sec": round(start_f, 3),
            "end_sec": round(end_f, 3),
        }
        raw_scene_id = item.get("scene_id")
        if isinstance(raw_scene_id, str) and raw_scene_id.strip():
            safe_scene_id = sanitize_untrusted_text(raw_scene_id, 64)
            if safe_scene_id:
                chapter["scene_id"] = safe_scene_id
        chapters.append(chapter)
    return chapters


def _validate_presenter(raw_presenter: Any) -> dict[str, str]:
    if not isinstance(raw_presenter, dict):
        return {"avatar_id": "", "voice_id": ""}
    raw_avatar = raw_presenter.get("avatar_id")
    raw_voice = raw_presenter.get("voice_id")
    avatar_id = sanitize_untrusted_text(raw_avatar, 64) if isinstance(raw_avatar, str) else ""
    voice_id = sanitize_untrusted_text(raw_voice, 64) if isinstance(raw_voice, str) else ""
    return {"avatar_id": avatar_id, "voice_id": voice_id}


def _validate_subject_types(raw_subjects: Any) -> list[str]:
    if not isinstance(raw_subjects, list):
        return ["synthetic"]
    cleaned: list[str] = []
    for item in raw_subjects:
        if isinstance(item, str) and item in _ALLOWED_SUBJECT_TYPES and item not in cleaned:
            cleaned.append(item)
    return cleaned or ["synthetic"]


def _load_tutorials_manifest(tutorials_root: Path, *, is_prod: bool = False) -> dict[str, Any] | None:
    """Load and strictly validate tutorials manifest.json (fail-closed, never raises 500)."""
    try:
        if not tutorials_root.exists() or not tutorials_root.is_dir():
            return None
        root_resolved = tutorials_root.resolve()
    except OSError:
        logger.warning("tutorials_root_unavailable")
        return None

    manifest_path = root_resolved / "manifest.json"
    if manifest_path.is_symlink():
        logger.warning("tutorials_manifest_symlink_rejected")
        return None
    if not manifest_path.exists():
        return None

    try:
        raw_bytes = _read_regular_nofollow_capped(manifest_path, max_bytes=_MAX_MANIFEST_BYTES)
        parsed = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        logger.warning("tutorials_manifest_invalid_or_unreadable")
        return None

    if not isinstance(parsed, dict):
        logger.warning("tutorials_manifest_not_object")
        return None
    if parsed.get("schema_version") != "1.0":
        logger.warning("tutorials_manifest_unsupported_schema")
        return None

    raw_tutorials = parsed.get("tutorials")
    if not isinstance(raw_tutorials, list):
        logger.warning("tutorials_manifest_missing_list")
        return None
    if len(raw_tutorials) > _MAX_MANIFEST_ENTRIES:
        logger.warning("tutorials_manifest_too_many_entries")
        return None

    generated_at_raw = parsed.get("generated_at")
    generated_at = (
        sanitize_untrusted_text(generated_at_raw, 64)
        if isinstance(generated_at_raw, str) and generated_at_raw.strip()
        else None
    )

    seen_slugs: set[str] = set()
    entries: list[dict[str, Any]] = []
    by_slug: dict[str, dict[str, Any]] = {}

    for item in raw_tutorials:
        if not isinstance(item, dict):
            continue

        raw_slug = item.get("slug")
        if (
            not isinstance(raw_slug, str)
            or len(raw_slug) > 64
            or not _SLUG_RE.fullmatch(raw_slug)
            or raw_slug in seen_slugs
        ):
            continue

        raw_title = item.get("title")
        if not isinstance(raw_title, str):
            continue
        title = sanitize_untrusted_text(raw_title, 160)
        if not title:
            continue

        mp4_sha_ok, mp4_sha256 = _validate_optional_sha256(item.get("mp4_sha256"))
        vtt_sha_ok, vtt_sha256 = _validate_optional_sha256(item.get("vtt_sha256"))
        poster_sha_ok, poster_sha256 = _validate_optional_sha256(item.get("poster_sha256"))
        if not (mp4_sha_ok and vtt_sha_ok and poster_sha_ok):
            continue

        duration_sec = item.get("duration_sec")
        width = item.get("width")
        height = item.get("height")
        fps = item.get("fps")
        if not _is_finite_number(duration_sec) or float(duration_sec) <= 0.0:
            continue
        if not _is_positive_int(width) or not _is_positive_int(height):
            continue
        if not _is_finite_number(fps) or not (24.0 <= float(fps) <= 60.0):
            continue

        mp4_file = _validate_asset_path(
            root_resolved,
            item.get("mp4_path"),
            allowed_exts=frozenset({".mp4"}),
        )
        if mp4_file is None or not _is_existing_regular_file(mp4_file):
            continue

        vtt_file: Path | None = None
        if item.get("vtt_path") is not None:
            vtt_file = _validate_asset_path(
                root_resolved,
                item.get("vtt_path"),
                allowed_exts=frozenset({".vtt"}),
            )
            if vtt_file is None or not _is_existing_regular_file(vtt_file):
                vtt_file = None

        poster_file: Path | None = None
        if item.get("poster_path") is not None:
            poster_file = _validate_asset_path(
                root_resolved,
                item.get("poster_path"),
                allowed_exts=_ALLOWED_POSTER_EXTS,
            )
            if poster_file is None or not _is_existing_regular_file(poster_file):
                poster_file = None

        # Fail closed in production when any served asset lacks a pinned SHA-256 digest.
        if is_prod:
            if not mp4_sha256:
                continue
            if vtt_file is not None and not vtt_sha256:
                continue
            if poster_file is not None and not poster_sha256:
                continue

        subject_types = _validate_subject_types(item.get("subject_types"))
        if "synthetic" in subject_types:
            synthetic_media_disclosure = True
        else:
            disclosure_raw = item.get("synthetic_media_disclosure", True)
            synthetic_media_disclosure = disclosure_raw if isinstance(disclosure_raw, bool) else True

        public_item: dict[str, Any] = {
            "slug": raw_slug,
            "title": title,
            "duration_sec": round(float(duration_sec), 3),
            "width": width,
            "height": height,
            "fps": int(fps) if float(fps).is_integer() else round(float(fps), 2),
            "chapters": _validate_chapters(item.get("chapters")),
            "synthetic_media_disclosure": synthetic_media_disclosure,
            "subject_types": subject_types,
            "default_presenter": _validate_presenter(item.get("default_presenter")),
            "video_url": f"/api/tutorials/{raw_slug}/video",
            "vtt_url": f"/api/tutorials/{raw_slug}/captions.vtt" if vtt_file is not None else None,
            "poster_url": f"/api/tutorials/{raw_slug}/poster" if poster_file is not None else None,
        }
        seen_slugs.add(raw_slug)
        entries.append(public_item)
        by_slug[raw_slug] = {
            "item": public_item,
            "mp4_file": mp4_file,
            "mp4_sha256": mp4_sha256,
            "vtt_file": vtt_file,
            "vtt_sha256": vtt_sha256,
            "poster_file": poster_file,
            "poster_sha256": poster_sha256,
        }

    return {
        "generated_at": generated_at,
        "entries": entries,
        "by_slug": by_slug,
    }


def _lookup_tutorial_entry(tutorials_root: Path, slug: str, *, is_prod: bool = False) -> dict[str, Any]:
    if (
        not slug
        or len(slug) > 64
        or "/" in slug
        or "\\" in slug
        or ".." in slug
        or not _SLUG_RE.fullmatch(slug)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial not found")
    manifest = _load_tutorials_manifest(tutorials_root, is_prod=is_prod)
    if manifest is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial not found")
    entry = manifest["by_slug"].get(slug)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial not found")
    return entry


def _detect_poster_mime(data: bytes) -> str | None:
    if len(data) >= 8 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 3 and data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@router.get("")
async def list_tutorials(
    _ctx: AuthContext = Depends(require_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    manifest = _load_tutorials_manifest(settings.tutorials_root, is_prod=settings.is_production())
    if manifest is None or not manifest["entries"]:
        return {
            "available": False,
            "generated_at": None,
            "tutorials": [],
        }
    return {
        "available": True,
        "generated_at": manifest["generated_at"],
        "tutorials": manifest["entries"],
    }


@router.get("/{slug}/video")
async def get_tutorial_video(
    slug: str,
    request: Request,
    _ctx: AuthContext = Depends(require_user),
    settings: Settings = Depends(get_settings),
) -> Response:
    entry = _lookup_tutorial_entry(settings.tutorials_root, slug, is_prod=settings.is_production())
    mp4_file: Path = entry["mp4_file"]
    expected_sha: str | None = entry.get("mp4_sha256")
    try:
        fd, st = _open_regular_nofollow(mp4_file, max_bytes=_MAX_MP4_BYTES)
        try:
            header = os.read(fd, 512)
            header_lower = header.lower()
            if (
                len(header) < 12
                or header[4:8] != b"ftyp"
                or header[8:12] not in _ALLOWED_MP4_BRANDS
                or b"<script" in header_lower
                or b"<?php" in header_lower
                or b"<svg" in header_lower
            ):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial video not found")
            if expected_sha is not None:
                if not _verify_mp4_digest_from_fd(
                    fd,
                    mp4_file=mp4_file,
                    st=st,
                    header=header,
                    expected_sha=expected_sha,
                ):
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Tutorial video not found",
                    )
        finally:
            os.close(fd)
    except OSError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial video not found")

    return build_range_audio_response(
        request,
        mp4_file,
        media_type="video/mp4",
        download_filename=f"{slug}.mp4",
    )


@router.get("/{slug}/captions.vtt")
async def get_tutorial_captions(
    slug: str,
    _ctx: AuthContext = Depends(require_user),
    settings: Settings = Depends(get_settings),
) -> Response:
    entry = _lookup_tutorial_entry(settings.tutorials_root, slug, is_prod=settings.is_production())
    vtt_file: Path | None = entry.get("vtt_file")
    expected_sha: str | None = entry.get("vtt_sha256")
    if vtt_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial captions not found")

    try:
        data = _read_regular_nofollow_capped(vtt_file, max_bytes=_MAX_VTT_BYTES)
    except OSError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial captions not found")

    if not _verify_sha256_bytes(data, expected_sha):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial captions not found")

    sanitized_vtt = _sanitize_webvtt_bytes(data)
    if sanitized_vtt is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial captions not found")

    return Response(
        content=sanitized_vtt,
        media_type="text/vtt; charset=utf-8",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{slug}/poster")
async def get_tutorial_poster(
    slug: str,
    _ctx: AuthContext = Depends(require_user),
    settings: Settings = Depends(get_settings),
) -> Response:
    entry = _lookup_tutorial_entry(settings.tutorials_root, slug, is_prod=settings.is_production())
    poster_file: Path | None = entry.get("poster_file")
    expected_sha: str | None = entry.get("poster_sha256")
    if poster_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial poster not found")

    try:
        data = _read_regular_nofollow_capped(poster_file, max_bytes=_MAX_POSTER_BYTES)
    except OSError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial poster not found")

    if not _verify_sha256_bytes(data, expected_sha):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial poster not found")

    matched_mime = _detect_poster_mime(data)
    if matched_mime is None or poster_file.suffix.lower() not in _POSTER_MIME_EXTS[matched_mime]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tutorial poster not found")

    return Response(
        content=data,
        media_type=matched_mime,
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )
