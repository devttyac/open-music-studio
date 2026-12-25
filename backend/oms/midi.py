"""Pluggable Audio-to-MIDI transcription (optional Basic Pitch ONNX + pure-Python CPU fallback) and SMF Type 0 writer."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path

from oms.audio import AudioValidationError, _build_minimal_media_env, _run_media_subprocess

MAX_MIDI_NOTES = 4096
MAX_TRANSCRIBE_SECONDS = 480.0
_TICKS_PER_BEAT = 480
_MIN_PITCH_HZ = 65.0  # ~C2
_MAX_PITCH_HZ = 1046.5  # ~C6
_MIN_NOTE_DURATION_SEC = 0.06
_SILENCE_RMS_THRESHOLD = 0.015
_MIN_AUTOCORR_PEAK = 0.55


@dataclass(frozen=True)
class MidiNote:
    start_sec: float
    end_sec: float
    pitch: int
    velocity: int = 96


def _encode_vlq(value: int) -> bytes:
    """Encode a non-negative integer as a MIDI Variable-Length Quantity."""
    val = max(0, int(value))
    out = [val & 0x7F]
    val >>= 7
    while val > 0:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.reverse()
    return bytes(out)


def encode_smf_type0(
    notes: list[MidiNote],
    *,
    bpm: int = 120,
    track_name: str = "Open Music Studio",
) -> bytes:
    """Encode MidiNote events into a valid Standard MIDI File (SMF Type 0)."""
    safe_bpm = max(40, min(240, int(bpm or 120)))
    us_per_beat = int(round(60_000_000 / float(safe_bpm)))
    ticks_per_sec = (_TICKS_PER_BEAT * safe_bpm) / 60.0

    safe_name = "".join(c for c in (track_name or "Open Music Studio") if 0x20 <= ord(c) <= 0x7E)[:64]
    name_bytes = safe_name.encode("ascii", errors="ignore") or b"Open Music Studio"

    events: list[tuple[int, int, bytes]] = []
    # Sort priority: 0 = note off, 1 = note on (at identical ticks, close prior note first)
    for note in notes[:MAX_MIDI_NOTES]:
        try:
            start_raw = float(note.start_sec)
            end_raw = float(note.end_sec)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start_raw) and math.isfinite(end_raw)):
            continue
        start_s = max(0.0, min(MAX_TRANSCRIBE_SECONDS, start_raw))
        end_s = max(start_s + 0.02, min(MAX_TRANSCRIBE_SECONDS + 0.02, end_raw))
        start_tick_f = start_s * ticks_per_sec
        end_tick_f = end_s * ticks_per_sec
        if not (math.isfinite(start_tick_f) and math.isfinite(end_tick_f)):
            continue
        start_tick = int(round(start_tick_f))
        end_tick = max(start_tick + 1, int(round(end_tick_f)))
        pitch = max(0, min(127, int(note.pitch)))
        vel = max(1, min(127, int(note.velocity)))
        events.append((start_tick, 1, bytes((0x90, pitch, vel))))
        events.append((end_tick, 0, bytes((0x80, pitch, 0))))

    events.sort(key=lambda item: (item[0], item[1], item[2][1]))

    track_buf = bytearray()
    track_buf += b"\x00\xFF\x03" + _encode_vlq(len(name_bytes)) + name_bytes
    track_buf += b"\x00\xFF\x51\x03" + us_per_beat.to_bytes(3, byteorder="big")

    last_tick = 0
    for tick, _, msg in events:
        delta = max(0, tick - last_tick)
        track_buf += _encode_vlq(delta) + msg
        last_tick = tick

    track_buf += b"\x00\xFF\x2F\x00"

    header = struct.pack(">4sIHHH", b"MThd", 6, 0, 1, _TICKS_PER_BEAT)
    track_header = struct.pack(">4sI", b"MTrk", len(track_buf))
    return header + track_header + bytes(track_buf)


def _read_and_validate_pcm_wav(
    wav_path: Path,
    *,
    max_bytes: int = 150 * 1024 * 1024,
) -> tuple[bytes, bytes, int, int, int, int]:
    """Single-open O_NOFOLLOW + S_ISREG + byte-cap + PCM WAV bounds validation.

    Returns (raw_wav_bytes, pcm_frames, nchannels, sampwidth, framerate, nframes).
    """
    if wav_path.is_symlink():
        raise AudioValidationError("Refusing symlink audio path")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(wav_path), flags)
    except OSError as exc:
        raise AudioValidationError("Audio file cannot be opened safely") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AudioValidationError("Audio path is not a regular file")
        if st.st_size == 0 or st.st_size > max_bytes:
            raise AudioValidationError("Audio file is empty or exceeds maximum allowed size")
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
        raw_bytes = b"".join(chunks)
    finally:
        os.close(fd)

    bio = io.BytesIO(raw_bytes)
    try:
        with wave.open(bio, "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            comptype = wf.getcomptype()
            if comptype != "NONE":
                raise AudioValidationError("Only uncompressed PCM WAV audio can be transcribed to MIDI")
            if nchannels not in (1, 2) or sampwidth not in (1, 2, 3, 4) or framerate <= 0 or nframes <= 0:
                raise AudioValidationError("Unsupported WAV format parameters for MIDI extraction")
            duration_sec = nframes / float(framerate)
            if duration_sec > MAX_TRANSCRIBE_SECONDS:
                raise AudioValidationError("Audio exceeds maximum duration for MIDI transcription")
            expected_data_bytes = nframes * nchannels * sampwidth
            data_pos = bio.tell()
            if data_pos + expected_data_bytes > len(raw_bytes):
                raise AudioValidationError("Truncated or malformed WAV audio payload")
            pcm_frames = wf.readframes(nframes)
    except (wave.Error, EOFError) as exc:
        raise AudioValidationError("Invalid or corrupted WAV audio file") from exc

    if len(pcm_frames) < expected_data_bytes:
        raise AudioValidationError("Truncated or malformed WAV audio payload")
    return raw_bytes, pcm_frames, nchannels, sampwidth, framerate, nframes


def _decode_pcm_mono_samples(
    frames: bytes,
    nchannels: int,
    sampwidth: int,
    *,
    decimate: int = 1,
) -> list[float]:
    """Decode uncompressed PCM bytes into normalized mono float samples in [-1.0, 1.0]."""
    frame_size = nchannels * sampwidth
    total_frames = len(frames) // frame_size
    step = max(1, int(decimate))
    samples: list[float] = []

    if sampwidth == 2:
        for i in range(0, total_frames, step):
            base = i * frame_size
            acc = 0.0
            for ch in range(nchannels):
                off = base + ch * 2
                acc += struct.unpack_from("<h", frames, off)[0] / 32768.0
            samples.append(acc / nchannels)
    elif sampwidth == 1:
        for i in range(0, total_frames, step):
            base = i * frame_size
            acc = 0.0
            for ch in range(nchannels):
                acc += (frames[base + ch] - 128) / 128.0
            samples.append(acc / nchannels)
    elif sampwidth == 3:
        for i in range(0, total_frames, step):
            base = i * frame_size
            acc = 0.0
            for ch in range(nchannels):
                off = base + ch * 3
                val = int.from_bytes(frames[off : off + 3], byteorder="little", signed=True)
                acc += val / 8388608.0
            samples.append(acc / nchannels)
    elif sampwidth == 4:
        for i in range(0, total_frames, step):
            base = i * frame_size
            acc = 0.0
            for ch in range(nchannels):
                off = base + ch * 4
                acc += struct.unpack_from("<i", frames, off)[0] / 2147483648.0
            samples.append(acc / nchannels)
    else:
        raise AudioValidationError("Unsupported PCM sample width for MIDI extraction")
    return samples


def _estimate_pitch_autocorr(window: list[float], sample_rate: float) -> int | None:
    """Estimate dominant monophonic MIDI pitch via strided normalized lag autocorrelation."""
    n = len(window)
    if n < 64:
        return None
    energy = sum(x * x for x in window)
    if energy <= 1e-9:
        return None
    rms = math.sqrt(energy / n)
    if rms < _SILENCE_RMS_THRESHOLD:
        return None

    min_lag = max(2, int(sample_rate / _MAX_PITCH_HZ))
    max_lag = min(n // 2, int(sample_rate / _MIN_PITCH_HZ))
    if max_lag <= min_lag:
        return None

    best_lag = -1
    best_score = 0.0
    for lag in range(min_lag, max_lag + 1):
        limit = n - lag
        num = 0.0
        den_a = 0.0
        den_b = 0.0
        for idx in range(0, limit, 2):
            a = window[idx]
            b = window[idx + lag]
            num += a * b
            den_a += a * a
            den_b += b * b
        denom = math.sqrt(den_a * den_b)
        if denom <= 1e-9:
            continue
        score = num / denom
        if score > best_score:
            best_score = score
            best_lag = lag

    if best_lag < 0 or best_score < _MIN_AUTOCORR_PEAK:
        return None

    freq_hz = sample_rate / float(best_lag)
    midi_pitch = int(round(69.0 + 12.0 * math.log2(freq_hz / 440.0)))
    if midi_pitch < 24 or midi_pitch > 96:
        return None
    return midi_pitch


def _check_cancelled(
    cancel_event: threading.Event | None,
    deadline_monotonic: float | None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("MIDI transcription cancelled")
    if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
        raise TimeoutError("MIDI transcription deadline exceeded")


def _extract_notes_from_pcm(
    frames: bytes,
    nchannels: int,
    sampwidth: int,
    framerate: int,
    *,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> list[MidiNote]:
    """Zero-dependency CPU pitch/onset tracker operating directly on validated in-memory PCM bytes."""
    _check_cancelled(cancel_event, deadline_monotonic)
    decimate = max(1, framerate // 8000)
    eff_sr = framerate / float(decimate)
    mono = _decode_pcm_mono_samples(frames, nchannels, sampwidth, decimate=decimate)
    if not mono:
        return []

    hop = max(400, int(round(eff_sr * 0.08)))
    win = hop
    notes: list[MidiNote] = []

    active_pitch: int | None = None
    active_start = 0.0
    active_rms_sum = 0.0
    active_count = 0

    def _flush(end_sec: float) -> None:
        nonlocal active_pitch, active_start, active_rms_sum, active_count
        if active_pitch is None:
            return
        dur = end_sec - active_start
        if dur >= _MIN_NOTE_DURATION_SEC and len(notes) < MAX_MIDI_NOTES:
            avg_rms = active_rms_sum / max(1, active_count)
            velocity = max(32, min(127, int(round(avg_rms * 320.0))))
            notes.append(MidiNote(start_sec=active_start, end_sec=end_sec, pitch=active_pitch, velocity=velocity))
        active_pitch = None
        active_rms_sum = 0.0
        active_count = 0

    offset = 0
    while offset + win <= len(mono) and len(notes) < MAX_MIDI_NOTES:
        _check_cancelled(cancel_event, deadline_monotonic)
        seg = mono[offset : offset + win]
        t_start = offset / eff_sr
        pitch = _estimate_pitch_autocorr(seg, eff_sr)
        rms = math.sqrt(sum(x * x for x in seg) / len(seg))
        if pitch is None:
            _flush(t_start)
        elif active_pitch == pitch:
            active_rms_sum += rms
            active_count += 1
        else:
            _flush(t_start)
            active_pitch = pitch
            active_start = t_start
            active_rms_sum = rms
            active_count = 1
        offset += hop

    _flush(len(mono) / eff_sr)
    return notes


def extract_notes_cpu_fallback(
    wav_path: Path,
    *,
    max_bytes: int = 150 * 1024 * 1024,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> list[MidiNote]:
    """Single-open validated wrapper around _extract_notes_from_pcm."""
    _, frames, nchannels, sampwidth, framerate, _ = _read_and_validate_pcm_wav(
        wav_path, max_bytes=max_bytes
    )
    return _extract_notes_from_pcm(
        frames,
        nchannels,
        sampwidth,
        framerate,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )


_BASIC_PITCH_SUBPROC_SCRIPT = (
    "import json, sys\n"
    "try:\n"
    "    from basic_pitch.inference import predict\n"
    "except (ImportError, ModuleNotFoundError):\n"
    "    sys.exit(3)\n"
    "_, _, events = predict(sys.argv[1])\n"
    "out = [[float(e[0]), float(e[1]), float(e[2]), float(e[3])] for e in events[:4096]]\n"
    "sys.stdout.write(json.dumps(out))\n"
)


def _try_extract_notes_basic_pitch(
    raw_wav_bytes: bytes,
    *,
    timeout_seconds: float = 25.0,
) -> list[MidiNote] | None:
    """Optional Spotify Basic Pitch ONNX backend; ALWAYS runs isolated via -I subprocess."""
    try:
        spec = importlib.util.find_spec("basic_pitch")
    except (ImportError, ModuleNotFoundError, ValueError):
        return None
    if spec is None:
        return None

    tmp_dir = tempfile.mkdtemp(prefix="oms_bp_")
    try:
        os.chmod(tmp_dir, 0o700)
        tmp_wav = Path(tmp_dir) / "input.wav"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp_wav), flags, 0o400)
        try:
            fh = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(raw_wav_bytes)
        os.chmod(tmp_wav, 0o400)

        minimal_env = _build_minimal_media_env(
            {
                "HOME": tmp_dir,
                "TMPDIR": tmp_dir,
                "OMP_NUM_THREADS": "1",
                "ORT_NUM_THREADS": "1",
            }
        )
        try:
            proc = _run_media_subprocess(
                [sys.executable, "-I", "-c", _BASIC_PITCH_SUBPROC_SCRIPT, str(tmp_wav)],
                timeout=max(1.0, float(timeout_seconds)),
                max_stdout_bytes=2 * 1024 * 1024,
                max_stderr_bytes=64 * 1024,
                env=minimal_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("Basic Pitch MIDI transcription timed out") from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if proc.returncode == 3:
        # Subprocess could not import basic_pitch.inference inside -I (e.g., user site-packages).
        return None
    if proc.returncode != 0:
        raise AudioValidationError("Basic Pitch MIDI transcription failed")
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AudioValidationError("Basic Pitch returned invalid note data") from exc
    if not isinstance(parsed, list):
        raise AudioValidationError("Basic Pitch returned unexpected note format")
    raw_events: list[object] = parsed

    notes: list[MidiNote] = []
    for event in raw_events[:MAX_MIDI_NOTES]:
        try:
            start_s = float(event[0])  # type: ignore[index]
            end_s = float(event[1])  # type: ignore[index]
            pitch_f = float(event[2])  # type: ignore[index]
            amp_f = float(event[3])  # type: ignore[index]
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(start_s) and math.isfinite(end_s) and math.isfinite(pitch_f) and math.isfinite(amp_f)):
            continue
        start_clamped = max(0.0, min(MAX_TRANSCRIBE_SECONDS, start_s))
        end_clamped = max(start_clamped + 0.02, min(MAX_TRANSCRIBE_SECONDS + 0.02, end_s))
        pitch_clamped = max(0.0, min(127.0, pitch_f))
        amp_clamped = max(0.0, min(1.0, amp_f))
        notes.append(
            MidiNote(
                start_sec=start_clamped,
                end_sec=end_clamped,
                pitch=int(round(pitch_clamped)),
                velocity=max(1, min(127, int(round(amp_clamped * 127.0)))),
            )
        )
    return notes


def transcribe_wav_to_midi(
    wav_path: Path,
    *,
    bpm: int = 120,
    track_name: str = "Open Music Studio",
    max_bytes: int = 150 * 1024 * 1024,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[bytes, str, int]:
    """Single-open validate WAV, transcribe to SMF Type 0 MIDI, and return (bytes, engine, count)."""
    raw_bytes, pcm_frames, nchannels, sampwidth, framerate, _ = _read_and_validate_pcm_wav(
        wav_path, max_bytes=max_bytes
    )
    _check_cancelled(cancel_event, deadline_monotonic)
    remaining = (
        max(1.0, deadline_monotonic - time.monotonic())
        if deadline_monotonic is not None
        else 25.0
    )
    bp_notes = _try_extract_notes_basic_pitch(raw_bytes, timeout_seconds=remaining)
    if bp_notes is not None:
        engine = "basic-pitch-onnx"
        notes = bp_notes
    else:
        engine = "oms-cpu-pitch-v1"
        notes = _extract_notes_from_pcm(
            pcm_frames,
            nchannels,
            sampwidth,
            framerate,
            cancel_event=cancel_event,
            deadline_monotonic=deadline_monotonic,
        )
    midi_bytes = encode_smf_type0(notes, bpm=bpm, track_name=track_name)
    return midi_bytes, engine, len(notes)
