"""Audio validation, hardened ffmpeg/ffprobe normalization, 256-bin waveform peaks, and HTTP 206 Range streaming."""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import secrets
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from fastapi import HTTPException, Request, status
from fastapi.responses import Response, StreamingResponse

# Disallowed binary / web executable signatures (defense-in-depth before audio signature checks).
_FORBIDDEN_SIGNATURES: tuple[bytes, ...] = (
    b"\x7fELF",  # Linux ELF binary
    b"MZ",  # Windows PE/DOS executable
    b"\xfe\xed\xfa\xce",  # Mach-O
    b"\xfe\xed\xfa\xcf",  # Mach-O 64
    b"\xcf\xfa\xed\xfe",  # Mach-O 64 LE
    b"\xca\xfe\xba\xbe",  # Mach-O universal / Java class
    b"<!DOCTYPE",
    b"<!doctype",
    b"<html",
    b"<HTML",
    b"<svg",
    b"<SVG",
    b"<script",
    b"<SCRIPT",
    b"<?php",
    b"#!/",
)

# Audio-compatible MP4/M4A major brands after `ftyp` (bytes 8..12).
_ALLOWED_MP4_BRANDS = frozenset({
    b"M4A ",
    b"M4B ",
    b"mp42",
    b"isom",
    b"iso2",
    b"mp41",
    b"dash",
})

# Explicit ffmpeg/ffprobe demuxer mapping from verified magic-byte MIME.
_MIME_TO_DEMUXER: dict[str, str] = {
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/mp4": "mov,mp4,m4a,3gp,3g2,mj2",
    "audio/webm": "matroska,webm",
}


class AudioValidationError(ValueError):
    """Raised when uploaded audio fails magic-byte, duration, or codec verification."""


AUDIO_DSP_SEMAPHORE = asyncio.Semaphore(2)
_USER_QUOTA_LOCKS: dict[str, asyncio.Lock] = {}


def get_user_quota_lock(user_id: str) -> asyncio.Lock:
    """Return a bounded per-user asyncio lock shared across DSP endpoints."""
    if len(_USER_QUOTA_LOCKS) > 1024:
        for uid in list(_USER_QUOTA_LOCKS.keys()):
            if not _USER_QUOTA_LOCKS[uid].locked():
                _USER_QUOTA_LOCKS.pop(uid, None)
            if len(_USER_QUOTA_LOCKS) <= 512:
                break
    lock = _USER_QUOTA_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _USER_QUOTA_LOCKS[user_id] = lock
    return lock


def detect_audio_mime_from_magic(header: bytes) -> str:
    """Validate strict audio magic bytes and reject HTML/SVG/PHP/executables/polyglots."""
    if not header or len(header) < 12:
        raise AudioValidationError("Audio file is too small or empty")

    stripped_lead = header.lstrip()
    for bad in _FORBIDDEN_SIGNATURES:
        if header.startswith(bad) or stripped_lead.startswith(bad):
            raise AudioValidationError("Rejected disallowed executable or script signature")

    # Quick polyglot guard in initial header window.
    head_lower = header[:512].lower()
    if b"<script" in head_lower or b"<?php" in head_lower or b"<svg" in head_lower:
        raise AudioValidationError("Rejected polyglot markup payload inside audio header")

    # WAV: RIFF....WAVE
    if header[0:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "audio/wav"

    # FLAC: fLaC
    if header[0:4] == b"fLaC":
        return "audio/flac"

    # Ogg (Opus/Vorbis): OggS
    if header[0:4] == b"OggS":
        return "audio/ogg"

    # WebM / Matroska (EBML): 1A 45 DF A3
    if header[0:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"

    # MP4 / M4A: ....ftyp<allowed_brand>
    if header[4:8] == b"ftyp":
        major_brand = header[8:12]
        if major_brand not in _ALLOWED_MP4_BRANDS:
            raise AudioValidationError("Unsupported MP4/M4A container brand")
        return "audio/mp4"

    # MP3: ID3 tag OR MPEG audio frame sync (0xFF 0xE0..0xFF, non-zero layer bits)
    if header[0:3] == b"ID3":
        return "audio/mpeg"
    if header[0] == 0xFF and (header[1] & 0xE0) == 0xE0 and (header[1] & 0x06) != 0:
        return "audio/mpeg"

    raise AudioValidationError(
        "Unsupported or unrecognized audio file format (allowed: WAV, MP3, M4A/MP4, FLAC, WebM, Ogg)"
    )


def demuxer_for_mime(mime: str | None) -> str | None:
    if not mime:
        return None
    return _MIME_TO_DEMUXER.get(mime)


def _find_binary(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"Required audio binary '{name}' not found on PATH")
    return found


@dataclass(slots=True)
class ProbeResult:
    duration_sec: float
    sample_rate: int
    channels: int
    has_audio: bool
    has_video: bool


def _build_minimal_media_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Construct a minimal allowlisted environment without application secrets."""
    env: dict[str, str] = {}
    for key in ("PATH", "LANG", "LC_ALL", "TMPDIR"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra_env:
        env.update(extra_env)
    return env


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Best-effort SIGKILL of the entire process group (pid == pgid under start_new_session=True)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def _run_media_subprocess(
    cmd: list[str],
    *,
    timeout: float,
    max_stdout_bytes: int = 2 * 1024 * 1024,
    max_stderr_bytes: int = 256 * 1024,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a media/DSP subprocess isolated in its own process group with minimal env and bounded reads."""
    proc_env = env if env is not None else _build_minimal_media_env()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=proc_env,
        shell=False,
        start_new_session=True,
        close_fds=True,
    )
    deadline = time.monotonic() + max(0.5, float(timeout))
    sel = selectors.DefaultSelector()
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_total = 0
    stderr_total = 0
    try:
        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
            sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)
            sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                raise subprocess.TimeoutExpired(cmd, timeout)
            events = sel.select(timeout=min(remaining, 0.2))
            for key, _ in events:
                fh = key.fileobj
                chunk = os.read(fh.fileno(), 65536)
                if not chunk:
                    sel.unregister(fh)
                    continue
                if key.data == "stdout":
                    stdout_total += len(chunk)
                    if stdout_total > max_stdout_bytes:
                        _kill_process_group(proc)
                        raise AudioValidationError("Subprocess stdout exceeded maximum allowed size")
                    stdout_chunks.append(chunk)
                else:
                    if stderr_total < max_stderr_bytes:
                        keep = max_stderr_bytes - stderr_total
                        stderr_chunks.append(chunk[:keep])
                    stderr_total += len(chunk)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill_process_group(proc)
            raise subprocess.TimeoutExpired(cmd, timeout)
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            raise
    except BaseException:
        if proc.poll() is None:
            _kill_process_group(proc)
        raise
    finally:
        sel.close()
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    return subprocess.CompletedProcess(
        args=cmd,
        returncode=returncode,
        stdout=b"".join(stdout_chunks).decode("utf-8", errors="replace"),
        stderr=b"".join(stderr_chunks).decode("utf-8", errors="replace"),
    )


def probe_audio_sync(file_path: Path, *, demuxer: str | None = None) -> ProbeResult:
    """Inspect media streams using hardened `ffprobe` with list args ONLY (`shell=False`)."""
    ffprobe_bin = _find_binary("ffprobe")
    cmd = [
        ffprobe_bin,
        "-protocol_whitelist",
        "file",
        "-v",
        "error",
    ]
    if demuxer:
        cmd.extend(["-f", demuxer])
    cmd.extend(
        [
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
        ]
    )
    proc = _run_media_subprocess(
        cmd,
        timeout=30,
        max_stdout_bytes=2 * 1024 * 1024,
        max_stderr_bytes=256 * 1024,
    )
    if proc.returncode != 0:
        raise AudioValidationError("Corrupt or unreadable audio file")

    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AudioValidationError("Unable to parse ffprobe output") from exc

    streams = info.get("streams") or []
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    # Allow attached picture (album art) ONLY if stripped by `-vn`; reject real video tracks.
    real_video_streams = [
        s
        for s in streams
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not audio_streams:
        raise AudioValidationError("File contains no valid audio stream")
    if real_video_streams:
        raise AudioValidationError("Video files are not permitted; upload audio only")

    fmt = info.get("format") or {}
    raw_duration = fmt.get("duration") or audio_streams[0].get("duration")
    try:
        duration_sec = float(raw_duration)
    except (TypeError, ValueError) as exc:
        raise AudioValidationError("Unable to determine audio duration") from exc
    if not math.isfinite(duration_sec) or duration_sec <= 0.0:
        raise AudioValidationError("Audio duration must be positive")

    sample_rate = int(audio_streams[0].get("sample_rate") or 48000)
    channels = int(audio_streams[0].get("channels") or 2)
    return ProbeResult(
        duration_sec=duration_sec,
        sample_rate=sample_rate,
        channels=channels,
        has_audio=True,
        has_video=False,
    )


def normalize_to_48k_wav_sync(
    src_path: Path,
    dest_wav_path: Path,
    max_duration_sec: float = 480.0,
    *,
    source_mime: str | None = None,
    attach_ai_provenance: bool = False,
) -> ProbeResult:
    """Validate audio, strip all metadata (`-map_metadata -1`), and normalize to 48 kHz stereo PCM WAV."""
    if source_mime is None:
        with open(src_path, "rb") as fh:
            header = fh.read(512)
        source_mime = detect_audio_mime_from_magic(header)
    demuxer = demuxer_for_mime(source_mime)

    probe = probe_audio_sync(src_path, demuxer=demuxer)
    if probe.duration_sec > max_duration_sec:
        raise AudioValidationError(
            f"Audio duration {probe.duration_sec:.1f}s exceeds maximum allowed {max_duration_sec:.0f}s"
        )

    ffmpeg_bin = _find_binary("ffmpeg")
    dest_wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-protocol_whitelist",
        "file",
        "-v",
        "error",
    ]
    if demuxer:
        cmd.extend(["-f", demuxer])
    cmd.extend(
        [
            "-i",
            str(src_path),
            "-t",
            str(max_duration_sec + 1.0),
            "-vn",
            "-map_metadata",
            "-1",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
        ]
    )
    if attach_ai_provenance:
        cmd.extend(
            [
                "-metadata",
                "software=Open Music Studio",
                "-metadata",
                "comment=Open Music Studio: AI-generated via ACE-Step 1.5",
            ]
        )
    cmd.append(str(dest_wav_path))

    proc = _run_media_subprocess(
        cmd,
        timeout=120,
        max_stdout_bytes=2 * 1024 * 1024,
        max_stderr_bytes=256 * 1024,
    )
    if proc.returncode != 0 or not dest_wav_path.exists():
        raise AudioValidationError("Failed to normalize uploaded audio via ffmpeg")

    normalized_probe = probe_audio_sync(dest_wav_path, demuxer="wav")
    if normalized_probe.duration_sec > max_duration_sec + 1.0:
        dest_wav_path.unlink(missing_ok=True)
        raise AudioValidationError("Normalized audio exceeds maximum allowed duration")
    return normalized_probe


def compute_waveform_peaks_sync(wav_path: Path, bins: int = 256) -> dict[str, object]:
    """Compute lightweight 256-bin stereo peak envelope (~2-4 KB JSON) from a 16-bit PCM WAV."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()

        if sample_width != 2 or n_frames == 0:
            return {
                "version": 1,
                "bins": bins,
                "sample_rate": sample_rate,
                "channels": channels,
                "duration_sec": round(n_frames / float(sample_rate or 48000), 3),
                "peaks": [[0.0, 0.0]] * bins,
            }

        frames_per_bin = max(1, math.ceil(n_frames / bins))
        peaks: list[list[float]] = []

        for _ in range(bins):
            raw = wf.readframes(frames_per_bin)
            if not raw:
                peaks.append([0.0, 0.0])
                continue
            sample_count = len(raw) // 2
            samples = struct.unpack(f"<{sample_count}h", raw)
            stride = max(1, sample_count // 1024)
            min_v = 0
            max_v = 0
            for idx in range(0, sample_count, stride):
                s = samples[idx]
                if s < min_v:
                    min_v = s
                if s > max_v:
                    max_v = s
            peaks.append([round(min_v / 32768.0, 4), round(max_v / 32767.0, 4)])

        duration_sec = round(n_frames / float(sample_rate), 3)
        return {
            "version": 1,
            "bins": len(peaks),
            "sample_rate": sample_rate,
            "channels": channels,
            "duration_sec": duration_sec,
            "peaks": peaks,
        }


async def normalize_and_compute_peaks(
    src_path: Path,
    dest_wav_path: Path,
    max_duration_sec: float = 480.0,
    bins: int = 256,
    *,
    source_mime: str | None = None,
    attach_ai_provenance: bool = False,
) -> tuple[ProbeResult, dict[str, object]]:
    """Async wrapper running hardened ffmpeg normalization and peak extraction off the event loop."""
    probe = await asyncio.to_thread(
        normalize_to_48k_wav_sync,
        src_path,
        dest_wav_path,
        max_duration_sec,
        source_mime=source_mime,
        attach_ai_provenance=attach_ai_provenance,
    )
    peaks = await asyncio.to_thread(compute_waveform_peaks_sync, dest_wav_path, bins)
    return probe, peaks


def read_regular_file_capped(src_path: Path, *, max_bytes: int = 150 * 1024 * 1024) -> bytes:
    """Safely read a regular non-symlink file with O_NOFOLLOW, fstat(S_ISREG), and strict byte cap."""
    if src_path.is_symlink():
        raise AudioValidationError("Refusing symlink audio path")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(src_path), flags)
    except OSError as exc:
        raise AudioValidationError("Audio file cannot be opened safely") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AudioValidationError("Audio path is not a regular file")
        if st.st_size == 0:
            raise AudioValidationError("Audio file is empty")
        if st.st_size > max_bytes:
            raise AudioValidationError("Audio file exceeds maximum allowed size")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise AudioValidationError("Audio file exceeds maximum allowed size")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _reverse_frames_chunk(chunk: bytes, frame_size: int) -> bytes:
    """Reverse complete audio frames inside a byte chunk without full-file copies."""
    if frame_size == 1:
        return chunk[::-1]
    if frame_size == 2:
        return memoryview(chunk).cast("H")[::-1].tobytes()
    if frame_size == 4:
        return memoryview(chunk).cast("I")[::-1].tobytes()
    if frame_size == 8:
        return memoryview(chunk).cast("Q")[::-1].tobytes()
    # 3-byte (24-bit mono) or 6-byte (24-bit stereo)
    n_frames = len(chunk) // frame_size
    out = bytearray(len(chunk))
    for i in range(n_frames):
        src_off = (n_frames - 1 - i) * frame_size
        dst_off = i * frame_size
        out[dst_off : dst_off + frame_size] = chunk[src_off : src_off + frame_size]
    return bytes(out)


def _write_wav_header(nchannels: int, sampwidth: int, framerate: int, data_bytes: int) -> bytes:
    """Build a canonical 44-byte RIFF/WAVE PCM header."""
    byte_rate = framerate * nchannels * sampwidth
    block_align = nchannels * sampwidth
    riff_size = 36 + data_bytes
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        riff_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        nchannels,
        framerate,
        byte_rate,
        block_align,
        sampwidth * 8,
        b"data",
        data_bytes,
    )


def reverse_wav_to_file(
    src_path: Path,
    dest_path: Path,
    *,
    max_bytes: int = 150 * 1024 * 1024,
    cancel_event: threading.Event | None = None,
) -> tuple[int, float]:
    """Stream-reverse an uncompressed PCM WAV file backwards in 64 KB chunks with O(1) memory."""
    if src_path.is_symlink():
        raise AudioValidationError("Refusing symlink audio path")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        src_fd = os.open(str(src_path), os.O_RDONLY | no_follow)
    except OSError as exc:
        raise AudioValidationError("Audio file cannot be opened safely") from exc

    tmp_path = dest_path.parent / f".{dest_path.name}.{secrets.token_hex(8)}.tmp"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(src_fd, "rb") as src_fh:
        st = os.fstat(src_fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise AudioValidationError("Audio path is not a regular file")
        if st.st_size == 0 or st.st_size > max_bytes:
            raise AudioValidationError("Audio file is empty or exceeds maximum allowed size")
        try:
            with wave.open(src_fh, "rb") as wf:
                nchannels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                framerate = wf.getframerate()
                nframes = wf.getnframes()
                comptype = wf.getcomptype()
                if comptype != "NONE":
                    raise AudioValidationError("Only uncompressed PCM WAV audio can be reversed")
                if nchannels not in (1, 2) or sampwidth not in (1, 2, 3, 4) or framerate <= 0 or nframes <= 0:
                    raise AudioValidationError("Unsupported WAV format parameters for reversal")
                frame_size = nchannels * sampwidth
                total_data_bytes = nframes * frame_size
                data_start = src_fh.tell()
                if data_start + total_data_bytes > st.st_size:
                    total_data_bytes = max(0, ((st.st_size - data_start) // frame_size) * frame_size)
                if total_data_bytes <= 0:
                    raise AudioValidationError("WAV frame buffer is empty or misaligned")
                actual_frames = total_data_bytes // frame_size

                chunk_frames = max(1, 65536 // frame_size)
                chunk_bytes = chunk_frames * frame_size
                out_fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | no_follow, 0o640)
                try:
                    with os.fdopen(out_fd, "wb") as dst_fh:
                        dst_fh.write(_write_wav_header(nchannels, sampwidth, framerate, total_data_bytes))
                        remaining = total_data_bytes
                        while remaining > 0:
                            if cancel_event is not None and cancel_event.is_set():
                                raise AudioValidationError("Audio reversal cancelled")
                            to_read = min(chunk_bytes, remaining)
                            src_pos = data_start + remaining - to_read
                            src_fh.seek(src_pos)
                            chunk = src_fh.read(to_read)
                            if len(chunk) != to_read:
                                raise AudioValidationError("Unexpected EOF while reversing WAV")
                            dst_fh.write(_reverse_frames_chunk(chunk, frame_size))
                            remaining -= to_read
                        dst_fh.flush()
                        os.fsync(dst_fh.fileno())
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
        except (wave.Error, EOFError) as exc:
            tmp_path.unlink(missing_ok=True)
            raise AudioValidationError("Invalid or corrupted WAV audio file") from exc

    if cancel_event is not None and cancel_event.is_set():
        tmp_path.unlink(missing_ok=True)
        raise AudioValidationError("Audio reversal cancelled")

    try:
        os.replace(str(tmp_path), str(dest_path))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    out_size = 44 + total_data_bytes
    duration_sec = round(actual_frames / float(framerate), 3)
    return out_size, duration_sec


def reverse_wav_bytes(src_path: Path, *, max_bytes: int = 150 * 1024 * 1024) -> tuple[bytes, float]:
    """Reverse an uncompressed PCM WAV file and return (wav_bytes, duration_sec)."""
    with tempfile.TemporaryDirectory(prefix="oms-rev-") as tmp_dir:
        dest = Path(tmp_dir) / "reversed.wav"
        _, duration_sec = reverse_wav_to_file(src_path, dest, max_bytes=max_bytes)
        return dest.read_bytes(), duration_sec


# ---------------------------------------------------------------------------
# RFC 9110 HTTP 206 Partial Content Range Streaming (Safari + Chromium)
# ---------------------------------------------------------------------------


def _iter_file_range(path: Path, start: int, length: int, chunk_size: int = 65536) -> Iterator[bytes]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def build_range_audio_response(
    request: Request,
    file_path: Path,
    media_type: str = "audio/wav",
    download_filename: str | None = None,
) -> Response:
    """Serve an audio file with full RFC 9110 `206 Partial Content`, `O_NOFOLLOW`, and `nosniff`."""
    if file_path.is_symlink():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio file not found")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(file_path), flags)
    except OSError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio file not found")
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio file not found")

    file_size = st.st_size
    etag = f'"{st.st_mtime_ns:x}-{file_size:x}"'
    base_headers = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    }
    if download_filename:
        safe_name = "".join(
            c if (c.isascii() and (c.isalnum() or c in "._- ")) else "_"
            for c in download_filename
        ).strip(" .")
        if not safe_name or set(safe_name) <= {"_", "-", "."}:
            safe_name = "audio.wav"
        base_headers["Content-Disposition"] = f'inline; filename="{safe_name}"'

    range_header = request.headers.get("range")
    if not range_header:
        headers = {**base_headers, "Content-Length": str(file_size)}
        return StreamingResponse(
            _iter_file_range(file_path, 0, file_size),
            status_code=status.HTTP_200_OK,
            media_type=media_type,
            headers=headers,
        )

    if not range_header.lower().startswith("bytes="):
        raise HTTPException(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            detail="Unsupported Range unit",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    range_spec = range_header[6:].split(",", 1)[0].strip()
    if "-" not in range_spec:
        raise HTTPException(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            detail="Malformed Range header",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    start_str, end_str = range_spec.split("-", 1)
    try:
        if start_str == "":
            suffix_len = int(end_str)
            if suffix_len <= 0:
                raise ValueError
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_str)
            end = file_size - 1 if end_str == "" else min(int(end_str), file_size - 1)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            detail="Invalid Range bounds",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    if start < 0 or start >= file_size or end < start:
        raise HTTPException(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            detail="Range Not Satisfiable",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    content_length = end - start + 1
    headers = {
        **base_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(content_length),
    }
    return StreamingResponse(
        _iter_file_range(file_path, start, content_length),
        status_code=status.HTTP_206_PARTIAL_CONTENT,
        media_type=media_type,
        headers=headers,
    )
