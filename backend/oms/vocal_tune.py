"""Pure-NumPy local CPU vocal pitch correction, key detection, TD-PSOLA synthesis, and 4-stem remixing."""

from __future__ import annotations

import math
import os
import secrets
import stat
import struct
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from oms.audio import AudioValidationError

NOTE_NAMES: tuple[str, ...] = (
    "C",
    "C#",
    "D",
    "D#",
    "E",
    "F",
    "F#",
    "G",
    "G#",
    "A",
    "A#",
    "B",
)

SCALE_INTERVALS: dict[str, tuple[int, ...]] = {
    "Major": (0, 2, 4, 5, 7, 9, 11),
    "Minor": (0, 2, 3, 5, 7, 8, 10),
    "Chromatic": (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
    "Pentatonic Major": (0, 2, 4, 7, 9),
    "Pentatonic Minor": (0, 3, 5, 7, 10),
    "Dorian": (0, 2, 3, 5, 7, 9, 10),
    "Mixolydian": (0, 2, 4, 5, 7, 9, 10),
}

_MAJOR_FAMILY_SCALES = frozenset({"Major", "Pentatonic Major", "Mixolydian"})
_MINOR_FAMILY_SCALES = frozenset({"Minor", "Pentatonic Minor", "Dorian"})

# Krumhansl-Schmuckler tonal hierarchy profiles (C-rooted).
_KS_MAJOR = np.array(
    [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88],
    dtype=np.float64,
)
_KS_MINOR = np.array(
    [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17],
    dtype=np.float64,
)

_MAX_DURATION_SEC = 480.0
_F0_MIN_HZ = 65.0
_F0_MAX_HZ = 1100.0
_YIN_WINDOW = 1024
_YIN_HALF = 512
_YIN_FFT_SIZE = 2 * _YIN_WINDOW  # 2048 >= W + W_half - 1 (no circular wraparound)
_YIN_THRESHOLD = 0.18
_UNVOICED_RMS_MIN = 0.0056  # ~ -45 dBFS
_UNVOICED_ZCR_MAX = 0.35


@dataclass(frozen=True, slots=True)
class VocalTuneParams:
    key: str = "Auto"
    scale: str = "Major"
    retune_speed: float = 0.25
    correction_strength: float = 0.85
    transpose_semitones: int = 0
    preserve_formants: bool = True


@dataclass(frozen=True, slots=True)
class VocalTuneResult:
    size_bytes: int
    duration_sec: float
    sample_rate: int
    channels: int
    detected_key: str
    applied_key: str
    scale: str
    voiced_ratio: float
    peak_before_limit: float
    peak_after_limit: float
    processing_ms: int


def _validate_params(params: VocalTuneParams) -> None:
    if params.key != "Auto" and params.key not in NOTE_NAMES:
        raise AudioValidationError(f"Unsupported vocal tune key: {params.key}")
    if params.scale not in SCALE_INTERVALS:
        raise AudioValidationError(f"Unsupported vocal tune scale: {params.scale}")
    if not math.isfinite(params.retune_speed) or not (0.0 <= params.retune_speed <= 1.0):
        raise AudioValidationError("retune_speed must be between 0.0 and 1.0")
    if not math.isfinite(params.correction_strength) or not (0.0 <= params.correction_strength <= 1.0):
        raise AudioValidationError("correction_strength must be between 0.0 and 1.0")
    if isinstance(params.transpose_semitones, bool) or not isinstance(params.transpose_semitones, int):
        raise AudioValidationError("transpose_semitones must be an integer")
    if not (-12 <= params.transpose_semitones <= 12):
        raise AudioValidationError("transpose_semitones must be between -12 and +12")


def _check_cancel_or_timeout(
    cancel_event: threading.Event | None,
    deadline_monotonic: float | None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("Vocal tuning cancelled")
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        raise TimeoutError("Vocal tuning timed out")


def _probe_wav_pcm_header(
    src_path: Path,
    *,
    max_bytes: int = 150 * 1024 * 1024,
) -> tuple[int, int, int]:
    """Validate an uncompressed PCM WAV header without decoding PCM samples. Returns `(channels, frames, sample_rate)`."""
    if src_path.is_symlink():
        raise AudioValidationError("Refusing symlink audio path")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(src_path), os.O_RDONLY | no_follow)
    except OSError as exc:
        raise AudioValidationError("Audio file cannot be opened safely") from exc

    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise AudioValidationError("Audio path is not a regular file")
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise AudioValidationError("Audio file is empty or exceeds maximum allowed size")
        try:
            with wave.open(fh, "rb") as wf:
                nchannels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                framerate = wf.getframerate()
                nframes = wf.getnframes()
                comptype = wf.getcomptype()
                if comptype != "NONE":
                    raise AudioValidationError("Only uncompressed PCM WAV audio is supported")
                if nchannels not in (1, 2) or sampwidth not in (1, 2, 3, 4) or framerate <= 0 or nframes <= 0:
                    raise AudioValidationError("Unsupported WAV format parameters")

                frame_size = nchannels * sampwidth
                data_start = fh.tell()
                available_frames = max(0, (st.st_size - data_start) // frame_size)
                frames_to_read = min(nframes, available_frames)
                if frames_to_read <= 0:
                    raise AudioValidationError("WAV frame buffer is empty or misaligned")

                duration_sec = frames_to_read / float(framerate)
                if not math.isfinite(duration_sec) or duration_sec <= 0.0 or duration_sec > _MAX_DURATION_SEC:
                    raise AudioValidationError(
                        f"Audio duration {duration_sec:.1f}s exceeds maximum allowed {_MAX_DURATION_SEC:.0f}s"
                    )
        except (wave.Error, EOFError, struct.error) as exc:
            raise AudioValidationError("Invalid or corrupted WAV audio file") from exc

    return nchannels, frames_to_read, framerate


def _read_wav_pcm_float(
    src_path: Path,
    *,
    max_bytes: int = 150 * 1024 * 1024,
) -> tuple[np.ndarray, int]:
    """Safely read an uncompressed PCM WAV file into float32 array `(channels, n_samples)` in `[-1, 1]`."""
    if src_path.is_symlink():
        raise AudioValidationError("Refusing symlink audio path")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(src_path), os.O_RDONLY | no_follow)
    except OSError as exc:
        raise AudioValidationError("Audio file cannot be opened safely") from exc

    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise AudioValidationError("Audio path is not a regular file")
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise AudioValidationError("Audio file is empty or exceeds maximum allowed size")
        try:
            with wave.open(fh, "rb") as wf:
                nchannels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                framerate = wf.getframerate()
                nframes = wf.getnframes()
                comptype = wf.getcomptype()
                if comptype != "NONE":
                    raise AudioValidationError("Only uncompressed PCM WAV audio is supported")
                if nchannels not in (1, 2) or sampwidth not in (1, 2, 3, 4) or framerate <= 0 or nframes <= 0:
                    raise AudioValidationError("Unsupported WAV format parameters")

                frame_size = nchannels * sampwidth
                data_start = fh.tell()
                available_frames = max(0, (st.st_size - data_start) // frame_size)
                frames_to_read = min(nframes, available_frames)
                if frames_to_read <= 0:
                    raise AudioValidationError("WAV frame buffer is empty or misaligned")

                duration_sec = frames_to_read / float(framerate)
                if not math.isfinite(duration_sec) or duration_sec <= 0.0 or duration_sec > _MAX_DURATION_SEC:
                    raise AudioValidationError(
                        f"Audio duration {duration_sec:.1f}s exceeds maximum allowed {_MAX_DURATION_SEC:.0f}s"
                    )

                raw = wf.readframes(frames_to_read)
        except (wave.Error, EOFError, struct.error) as exc:
            raise AudioValidationError("Invalid or corrupted WAV audio file") from exc

    usable_len = (len(raw) // frame_size) * frame_size
    if usable_len <= 0:
        raise AudioValidationError("WAV audio contains no complete frames")
    if usable_len != len(raw):
        raw = raw[:usable_len]

    if sampwidth == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        s24 = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int32) << 16)
        )
        s24 = np.where((s24 & 0x800000) != 0, s24 - 0x1000000, s24)
        samples = s24.astype(np.float32) / 8388608.0
    else:  # sampwidth == 4
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0

    audio = np.ascontiguousarray(samples.reshape(-1, nchannels).T, dtype=np.float32)
    return audio, framerate


def _build_wav_header(nchannels: int, sampwidth: int, framerate: int, data_bytes: int) -> bytes:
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
        1,
        nchannels,
        framerate,
        byte_rate,
        block_align,
        sampwidth * 8,
        b"data",
        data_bytes,
    )


def _write_wav_pcm16_atomic(
    dest_path: Path,
    audio: np.ndarray,
    sample_rate: int,
    *,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> int:
    """Atomically write `(channels, n_samples)` float audio as 16-bit PCM WAV in bounded chunks with O_NOFOLLOW + fsync."""
    nchannels, n_samples = audio.shape
    data_bytes = n_samples * nchannels * 2
    header = _build_wav_header(nchannels, 2, sample_rate, data_bytes)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / f".{dest_path.name}.{secrets.token_hex(8)}.tmp"
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    out_fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | no_follow, 0o640)
    try:
        with os.fdopen(out_fd, "wb") as dst_fh:
            dst_fh.write(header)
            chunk_frames = 262144
            for offset in range(0, n_samples, chunk_frames):
                _check_cancel_or_timeout(cancel_event, deadline_monotonic)
                seg = audio[:, offset : offset + chunk_frames]
                clipped = np.clip(seg, -1.0, 1.0)
                pcm16 = np.round(clipped * 32767.0).astype("<i2")
                dst_fh.write(np.ascontiguousarray(pcm16.T).tobytes())
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        _check_cancel_or_timeout(cancel_event, deadline_monotonic)
        os.replace(str(tmp_path), str(dest_path))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return 44 + data_bytes


def estimate_f0_yin(
    mono: np.ndarray,
    sample_rate: int,
    *,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """FFT-accelerated YIN pitch tracker (`n_fft = 2 * W = 2048`) with RMS/ZCR/CMNDF unvoiced gating.

    Returns `(f0_hz, frame_rms, frame_centers_samples, hop_sec)`.
    """
    _check_cancel_or_timeout(cancel_event, deadline_monotonic)
    mono_f32 = np.asarray(mono, dtype=np.float32)

    if sample_rate > 24000:
        decim = max(1, int(round(sample_rate / 16000.0)))
    else:
        decim = 1

    eff_sr = float(sample_rate) / float(decim)
    if decim > 1:
        n_trim = (mono_f32.shape[0] // decim) * decim
        if n_trim == 0:
            x_decim = np.empty(0, dtype=np.float32)
        else:
            x_decim = mono_f32[:n_trim].reshape(-1, decim).mean(axis=1, dtype=np.float32)
    else:
        x_decim = mono_f32

    hop_decim = max(1, int(round(0.010 * eff_sr)))
    hop_sec = float(hop_decim * decim) / float(sample_rate)

    # Short-clip guard: return clean all-unvoiced passthrough if shorter than one YIN window.
    if x_decim.shape[0] < _YIN_WINDOW:
        return (
            np.empty(0, dtype=np.float32),
            np.empty(0, dtype=np.float32),
            np.empty(0, dtype=np.float64),
            hop_sec,
        )

    all_views = np.lib.stride_tricks.sliding_window_view(x_decim, _YIN_WINDOW)
    frames = all_views[::hop_decim]
    n_frames = frames.shape[0]
    frame_centers = (np.arange(n_frames, dtype=np.float64) * hop_decim + (_YIN_WINDOW * 0.5)) * float(decim)

    frame_rms = np.sqrt(np.mean(frames * frames, axis=1, dtype=np.float32))
    signs = frames >= 0.0
    frame_zcr = np.mean(signs[:, :-1] != signs[:, 1:], axis=1, dtype=np.float32)

    active_indices = np.flatnonzero((frame_rms >= _UNVOICED_RMS_MIN) & (frame_zcr <= _UNVOICED_ZCR_MAX))
    f0 = np.zeros(n_frames, dtype=np.float32)

    tau_min = max(2, int(eff_sr / _F0_MAX_HZ))
    tau_max = min(_YIN_HALF - 2, int(eff_sr / _F0_MIN_HZ))
    if active_indices.size == 0 or tau_max <= tau_min:
        return f0, frame_rms, frame_centers, hop_sec

    taus = np.arange(1, _YIN_HALF, dtype=np.float32)
    batch_size = 1024
    for start in range(0, active_indices.size, batch_size):
        _check_cancel_or_timeout(cancel_event, deadline_monotonic)
        idx_batch = active_indices[start : start + batch_size]
        batch = np.ascontiguousarray(frames[idx_batch], dtype=np.float32)

        sq = batch * batch
        sq_pad = np.empty((batch.shape[0], _YIN_WINDOW + 1), dtype=np.float32)
        sq_pad[:, 0] = 0.0
        np.cumsum(sq, axis=1, out=sq_pad[:, 1:])

        e_0 = sq_pad[:, _YIN_HALF : _YIN_HALF + 1]
        e_tau = sq_pad[:, _YIN_HALF : _YIN_HALF + _YIN_HALF] - sq_pad[:, :_YIN_HALF]

        spec_a = np.fft.rfft(batch[:, :_YIN_HALF], n=_YIN_FFT_SIZE, axis=1)
        spec_b = np.fft.rfft(batch, n=_YIN_FFT_SIZE, axis=1)
        corr = np.fft.irfft(np.conj(spec_a) * spec_b, n=_YIN_FFT_SIZE, axis=1)[:, :_YIN_HALF]

        diff = np.maximum(e_0 + e_tau - 2.0 * corr, 0.0)

        cmndf = np.empty_like(diff)
        cmndf[:, 0] = 1.0
        cumsum_d = np.cumsum(diff[:, 1:], axis=1)
        cmndf[:, 1:] = diff[:, 1:] * taus / np.maximum(cumsum_d, 1e-12)

        window = cmndf[:, tau_min : tau_max + 1]
        next_window = cmndf[:, tau_min + 1 : tau_max + 2]
        local_min_cand = (window < _YIN_THRESHOLD) & (window <= next_window)
        has_pitch = np.any(local_min_cand, axis=1)
        if not np.any(has_pitch):
            continue

        hit_rows = np.flatnonzero(has_pitch)
        best_rel = np.argmax(local_min_cand[hit_rows], axis=1)
        tau_int = best_rel + tau_min

        # 3-point parabolic interpolation for sub-sample period precision.
        y0 = cmndf[hit_rows, tau_int - 1].astype(np.float64)
        y1 = cmndf[hit_rows, tau_int].astype(np.float64)
        y2 = cmndf[hit_rows, tau_int + 1].astype(np.float64)
        denom = 2.0 * (y0 - 2.0 * y1 + y2)
        shift = np.where(np.abs(denom) > 1e-12, (y0 - y2) / np.where(np.abs(denom) > 1e-12, denom, 1.0), 0.0)
        shift = np.clip(shift, -0.5, 0.5)
        tau_refined = tau_int.astype(np.float64) + shift
        est_hz = eff_sr / np.maximum(tau_refined, 1.0)
        valid = (est_hz >= _F0_MIN_HZ) & (est_hz <= _F0_MAX_HZ)
        f0[idx_batch[hit_rows[valid]]] = est_hz[valid].astype(np.float32)

    # 3-frame median filter inside contiguous voiced runs (>= 3 frames) to eliminate isolated octave spikes.
    voiced = f0 > 0.0
    if np.any(voiced):
        padded = np.concatenate(([False], voiced, [False]))
        starts = np.flatnonzero(padded[1:] & ~padded[:-1])
        ends = np.flatnonzero(~padded[1:] & padded[:-1])
        filtered = f0.copy()
        for s, e in zip(starts, ends):
            if e - s >= 3:
                seg = f0[s:e]
                filtered[s + 1 : e - 1] = np.median(
                    np.stack((seg[:-2], seg[1:-1], seg[2:]), axis=0),
                    axis=0,
                )
        f0 = filtered

    return f0, frame_rms, frame_centers, hop_sec


def detect_musical_key(f0_hz: np.ndarray, frame_rms: np.ndarray, scale: str) -> str:
    """Detect tonic pitch class using RMS-weighted chroma + Krumhansl-Schmuckler profile correlation."""
    voiced_mask = f0_hz > 0.0
    if not np.any(voiced_mask):
        return "C"

    midi = 69.0 + 12.0 * np.log2(f0_hz[voiced_mask].astype(np.float64) / 440.0)
    nearest = np.round(midi)
    pitch_classes = nearest.astype(np.int64) % 12
    proximity = np.maximum(0.25, 1.0 - np.abs(midi - nearest))
    weights = frame_rms[voiced_mask].astype(np.float64) * proximity

    chroma = np.bincount(pitch_classes, weights=weights, minlength=12).astype(np.float64)
    if float(np.sum(chroma)) <= 1e-12:
        return "C"

    c_centered = chroma - np.mean(chroma)
    c_norm = float(np.linalg.norm(c_centered))
    if c_norm <= 1e-12:
        return NOTE_NAMES[int(np.argmax(chroma))]

    profiles: list[np.ndarray]
    if scale in _MAJOR_FAMILY_SCALES:
        profiles = [_KS_MAJOR]
    elif scale in _MINOR_FAMILY_SCALES:
        profiles = [_KS_MINOR]
    else:
        profiles = [_KS_MAJOR, _KS_MINOR]

    best_root = 0
    best_corr = -float("inf")
    for profile in profiles:
        p_centered = profile - np.mean(profile)
        p_norm = float(np.linalg.norm(p_centered))
        for root in range(12):
            rotated = np.roll(p_centered, root)
            corr = float(np.dot(c_centered, rotated)) / (c_norm * p_norm + 1e-12)
            if corr > best_corr:
                best_corr = corr
                best_root = root

    return NOTE_NAMES[best_root]


def _compute_target_ratios(
    f0_hz: np.ndarray,
    *,
    applied_key: str,
    scale: str,
    retune_speed: float,
    correction_strength: float,
    transpose_semitones: int,
    hop_sec: float,
) -> np.ndarray:
    """Quantize voiced pitches to the target scale, blend strength, transpose, and smooth retune speed."""
    ratios = np.ones_like(f0_hz, dtype=np.float32)
    voiced = f0_hz > 0.0
    if not np.any(voiced):
        return ratios

    root_pc = NOTE_NAMES.index(applied_key)
    intervals = SCALE_INTERVALS[scale]
    allowed_pcs = {(root_pc + iv) % 12 for iv in intervals}
    scale_notes = np.array([n for n in range(128) if (n % 12) in allowed_pcs], dtype=np.float64)

    midi_all = np.zeros_like(f0_hz, dtype=np.float64)
    midi_all[voiced] = 69.0 + 12.0 * np.log2(f0_hz[voiced].astype(np.float64) / 440.0)

    nearest_idx = np.argmin(np.abs(midi_all[voiced, None] - scale_notes[None, :]), axis=1)
    m_scale = scale_notes[nearest_idx]

    m_corr = midi_all[voiced] + float(correction_strength) * (m_scale - midi_all[voiced])
    m_target_raw = m_corr + float(transpose_semitones)
    delta_raw = np.zeros_like(f0_hz, dtype=np.float64)
    delta_raw[voiced] = m_target_raw - midi_all[voiced]

    if retune_speed <= 1e-4:
        delta_smooth = delta_raw
    else:
        tau = 0.12 * float(retune_speed)
        alpha = math.exp(-hop_sec / max(tau, 1e-6))
        one_minus_alpha = 1.0 - alpha
        delta_smooth = delta_raw.copy()
        padded = np.concatenate(([False], voiced, [False]))
        starts = np.flatnonzero(padded[1:] & ~padded[:-1])
        ends = np.flatnonzero(~padded[1:] & padded[:-1])
        for s, e in zip(starts, ends):
            state = float(delta_raw[s])
            delta_smooth[s] = state
            for idx in range(s + 1, e):
                state = alpha * state + one_minus_alpha * float(delta_raw[idx])
                delta_smooth[idx] = state

    raw_ratios = np.power(2.0, delta_smooth[voiced] / 12.0)
    ratios[voiced] = np.clip(raw_ratios, 0.25, 4.0).astype(np.float32)
    return ratios


def _extract_fundamental_band(
    audio: np.ndarray,
    sample_rate: int,
    f0_hz: np.ndarray,
    frame_centers: np.ndarray,
    *,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> np.ndarray:
    """Extract fundamental band (`< 1.35 * f0(t)`) with per-batch STFT masks; caller forms high-band on tiny grains."""
    n_channels, n_samples = audio.shape
    n_blk = 4096
    h_blk = 2048
    win_stft = (0.5 * (1.0 - np.cos(2.0 * np.pi * np.arange(n_blk, dtype=np.float32) / float(n_blk)))).astype(
        np.float32
    )

    pad_l = h_blk
    n_pad = pad_l + n_samples + n_blk
    n_stft = 1 + (n_pad - n_blk) // h_blk

    stft_centers = (np.arange(n_stft, dtype=np.float64) * h_blk + (n_blk * 0.5) - pad_l)
    voiced_idx = np.flatnonzero(f0_hz > 0.0)
    if voiced_idx.size > 0:
        f0_local = np.interp(stft_centers, frame_centers[voiced_idx], f0_hz[voiced_idx]).astype(np.float32)
    else:
        f0_local = np.full(n_stft, 220.0, dtype=np.float32)

    freqs = np.fft.rfftfreq(n_blk, d=1.0 / float(sample_rate)).astype(np.float32)
    f_cut = 1.35 * f0_local
    bw = np.maximum(50.0, 0.25 * f0_local)

    sig_lp = np.empty((n_channels, n_samples), dtype=np.float32)
    batch_frames = 512
    # Process one channel at a time so padded buffers are only (1, n_pad), cutting peak RAM in half.
    padded_ch = np.zeros(n_pad, dtype=np.float32)
    out_pad_ch = np.zeros(n_pad, dtype=np.float32)
    for ch in range(n_channels):
        padded_ch.fill(0.0)
        padded_ch[pad_l : pad_l + n_samples] = audio[ch]
        out_pad_ch.fill(0.0)
        frames = np.lib.stride_tricks.sliding_window_view(padded_ch, n_blk)[::h_blk][:n_stft]
        for start in range(0, n_stft, batch_frames):
            _check_cancel_or_timeout(cancel_event, deadline_monotonic)
            end = min(n_stft, start + batch_frames)
            u = np.clip((freqs[None, :] - f_cut[start:end, None]) / bw[start:end, None], -0.5, 0.5)
            lp_mask = (0.5 * (1.0 - np.sin(np.pi * u))).astype(np.float32)
            spec = np.fft.rfft(frames[start:end] * win_stft[None, :], axis=1)
            rec = np.fft.irfft(spec * lp_mask, n=n_blk, axis=1).astype(np.float32)
            for idx in range(end - start):
                pos = (start + idx) * h_blk
                out_pad_ch[pos : pos + n_blk] += rec[idx]
        sig_lp[ch] = out_pad_ch[pad_l : pad_l + n_samples]
    del padded_ch, out_pad_ch
    return sig_lp


def _td_psola_synthesize(
    audio: np.ndarray,
    sample_rate: int,
    f0_hz: np.ndarray,
    ratios: np.ndarray,
    frame_centers: np.ndarray,
    hop_sec: float,
    *,
    preserve_formants: bool,
    mono: np.ndarray | None = None,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> np.ndarray:
    """Pitch-synchronous TD-PSOLA synthesis preserving unvoiced regions and 10 ms boundary crossfades."""
    n_channels, n_samples = audio.shape
    n_frames = f0_hz.shape[0]
    if n_frames == 0 or n_samples == 0:
        return audio.copy()

    voiced = f0_hz > 0.0
    if not np.any(voiced):
        return audio.copy()

    if mono is None:
        if n_channels == 1:
            mono = audio[0]
        else:
            mono = np.mean(audio, axis=0, dtype=np.float32)

    hop_orig = hop_sec * float(sample_rate)

    padded = np.concatenate(([False], voiced, [False]))
    runs_start = np.flatnonzero(padded[1:] & ~padded[:-1])
    runs_end = np.flatnonzero(~padded[1:] & padded[:-1])

    synth = np.zeros_like(audio, dtype=np.float32)
    win_acc = np.zeros(n_samples, dtype=np.float32)
    voiced_sample_mask = np.zeros(n_samples, dtype=bool)
    hann_cache: dict[int, np.ndarray] = {}

    use_two_band = preserve_formants and bool(np.any(ratios[voiced] < 0.98))
    if use_two_band:
        audio_lp = _extract_fundamental_band(
            audio,
            sample_rate,
            f0_hz,
            frame_centers,
            cancel_event=cancel_event,
            deadline_monotonic=deadline_monotonic,
        )
        synth_lp = np.zeros_like(audio, dtype=np.float32)
        win_acc_lp = np.zeros(n_samples, dtype=np.float32)
    else:
        audio_lp = None
        synth_lp = None
        win_acc_lp = None

    def _get_hann(half_w: int) -> np.ndarray:
        w = hann_cache.get(half_w)
        if w is None:
            length = 2 * half_w + 1
            w = (0.5 * (1.0 - np.cos(2.0 * np.pi * np.arange(length, dtype=np.float32) / float(length - 1)))).astype(
                np.float32
            )
            hann_cache[half_w] = w
        return w

    epochs_processed = 0
    for f_start, f_end in zip(runs_start, runs_end):
        _check_cancel_or_timeout(cancel_event, deadline_monotonic)

        # Require at least 2 consecutive voiced frames (~20 ms) when surrounded by unvoiced frames
        # to avoid tuning transient single-frame consonant clicks.
        if (f_end - f_start) < 2 and n_frames > 2:
            continue

        seg_start = 0 if f_start == 0 else max(0, int(round(frame_centers[f_start] - 0.5 * hop_orig)))
        seg_end = n_samples if f_end == n_frames else min(n_samples, int(round(frame_centers[f_end - 1] + 0.5 * hop_orig)))
        if seg_end - seg_start < 16:
            continue

        seg_centers = frame_centers[f_start:f_end]
        seg_f0 = f0_hz[f_start:f_end]
        seg_ratios = ratios[f_start:f_end]

        def _lookup_f0_ratio(sample_pos: float) -> tuple[float, float]:
            if seg_centers.shape[0] == 1:
                return float(seg_f0[0]), float(seg_ratios[0])
            pos_f = float(np.interp(sample_pos, seg_centers, np.arange(seg_centers.shape[0], dtype=np.float64)))
            idx0 = int(math.floor(pos_f))
            idx1 = min(seg_centers.shape[0] - 1, idx0 + 1)
            frac = pos_f - idx0
            f0_v = (1.0 - frac) * float(seg_f0[idx0]) + frac * float(seg_f0[idx1])
            rat_v = (1.0 - frac) * float(seg_ratios[idx0]) + frac * float(seg_ratios[idx1])
            return f0_v, rat_v

        seg_mono = mono[seg_start:seg_end]
        polarity = 1.0 if float(np.max(seg_mono)) >= -float(np.min(seg_mono)) else -1.0

        f0_init, ratio_init = _lookup_f0_ratio(float(seg_start))
        t0_init = float(sample_rate) / max(f0_init, _F0_MIN_HZ)
        first_hi = min(seg_end, seg_start + max(4, int(round(1.25 * t0_init))))
        first_peak = seg_start + int(np.argmax(polarity * mono[seg_start:first_hi]))

        e_pos_list: list[int] = [first_peak]
        e_t0_list: list[float] = [t0_init]
        e_ratio_list: list[float] = [ratio_init]

        t_prev = first_peak
        t0_prev = t0_init
        while True:
            # Period-midpoint lookahead ensures upward pitch jumps update step size before skipping a period.
            t_look = min(float(seg_end - 1), float(t_prev) + 0.5 * t0_prev)
            f0_cur, ratio_cur = _lookup_f0_ratio(t_look)
            t0_cur = float(sample_rate) / max(f0_cur, _F0_MIN_HZ)

            win_lo = max(t_prev + 1, int(round(float(t_prev) + 0.75 * t0_cur)))
            if win_lo >= seg_end:
                break
            win_hi = min(seg_end, int(round(float(t_prev) + 1.25 * t0_cur)) + 1)
            if win_hi <= win_lo:
                break

            t_cur = win_lo + int(np.argmax(polarity * mono[win_lo:win_hi]))
            e_pos_list.append(t_cur)
            e_t0_list.append(t0_cur)
            e_ratio_list.append(ratio_cur)
            t_prev = t_cur
            t0_prev = t0_cur

        e_pos = np.array(e_pos_list, dtype=np.int64)
        e_t0 = np.array(e_t0_list, dtype=np.float64)
        e_ratio = np.array(e_ratio_list, dtype=np.float64)
        n_epochs = e_pos.shape[0]
        if n_epochs == 0:
            continue

        voiced_sample_mask[seg_start:seg_end] = True
        seg_two_band = use_two_band and bool(np.min(seg_ratios) < 0.98)
        t_s = float(seg_start)
        idx_cursor = 0
        while t_s < float(seg_end):
            if (epochs_processed & 255) == 0:
                _check_cancel_or_timeout(cancel_event, deadline_monotonic)
            epochs_processed += 1

            while idx_cursor + 1 < n_epochs and abs(float(e_pos[idx_cursor + 1]) - t_s) <= abs(
                float(e_pos[idx_cursor]) - t_s
            ):
                idx_cursor += 1

            epoch_i = int(e_pos[idx_cursor])
            t0_i = float(e_t0[idx_cursor])
            ratio_i = float(e_ratio[idx_cursor])
            t1 = t0_i / ratio_i
            t_s_int = int(round(t_s))

            if preserve_formants:
                half_w = max(4, int(round(t0_i)))
                win = _get_hann(half_w)
                k_min = max(-half_w, -epoch_i, -t_s_int)
                k_max = min(half_w, n_samples - 1 - epoch_i, n_samples - 1 - t_s_int)
                if seg_two_band:
                    assert audio_lp is not None and synth_lp is not None and win_acc_lp is not None
                    if k_min <= k_max:
                        w_slice = win[half_w + k_min : half_w + k_max + 1]
                        hp_grain = (
                            audio[:, epoch_i + k_min : epoch_i + k_max + 1]
                            - audio_lp[:, epoch_i + k_min : epoch_i + k_max + 1]
                        )
                        synth[:, t_s_int + k_min : t_s_int + k_max + 1] += hp_grain * w_slice[None, :]
                        win_acc[t_s_int + k_min : t_s_int + k_max + 1] += w_slice

                    half_dst = max(4, int(round(t1)))
                    win_dst = _get_hann(half_dst)
                    s_lo = max(0, epoch_i - half_w)
                    s_hi = min(n_samples, epoch_i + half_w + 1)
                    if s_hi > s_lo:
                        k_dst = np.arange(-half_dst, half_dst + 1, dtype=np.float64)
                        src_coords = float(epoch_i) + k_dst * ratio_i
                        d_k_min = max(-half_dst, -t_s_int)
                        d_k_max = min(half_dst, n_samples - 1 - t_s_int)
                        if d_k_min <= d_k_max:
                            lo_off = half_dst + d_k_min
                            hi_off = half_dst + d_k_max + 1
                            q_coords = src_coords[lo_off:hi_off]
                            w_dst_slice = win_dst[lo_off:hi_off]
                            dst_lo = t_s_int + d_k_min
                            dst_hi = t_s_int + d_k_max + 1
                            ib_lo = int(np.searchsorted(q_coords, float(s_lo), side="left"))
                            ib_hi = int(np.searchsorted(q_coords, float(s_hi - 1), side="right"))
                            if ib_hi > ib_lo:
                                q_valid = q_coords[ib_lo:ib_hi]
                                idx0 = np.floor(q_valid).astype(np.int64)
                                idx1 = np.minimum(idx0 + 1, s_hi - 1)
                                frac = (q_valid - idx0).astype(np.float32)
                                interp_vals = (
                                    (1.0 - frac[None, :]) * audio_lp[:, idx0]
                                    + frac[None, :] * audio_lp[:, idx1]
                                ) * w_dst_slice[ib_lo:ib_hi][None, :]
                                synth_lp[:, dst_lo + ib_lo : dst_lo + ib_hi] += interp_vals
                            win_acc_lp[dst_lo:dst_hi] += w_dst_slice
                else:
                    if k_min <= k_max:
                        w_slice = win[half_w + k_min : half_w + k_max + 1]
                        synth[:, t_s_int + k_min : t_s_int + k_max + 1] += (
                            audio[:, epoch_i + k_min : epoch_i + k_max + 1] * w_slice[None, :]
                        )
                        win_acc[t_s_int + k_min : t_s_int + k_max + 1] += w_slice
            else:
                half_src = max(4, int(round(t0_i)))
                half_dst = max(4, int(round(t1)))
                win = _get_hann(half_dst)
                s_lo = max(0, epoch_i - half_src)
                s_hi = min(n_samples, epoch_i + half_src + 1)
                if s_hi > s_lo:
                    src_x = np.arange(s_lo, s_hi, dtype=np.float64)
                    k_dst = np.arange(-half_dst, half_dst + 1, dtype=np.float64)
                    src_coords = float(epoch_i) + k_dst * ratio_i

                    d_k_min = max(-half_dst, -t_s_int)
                    d_k_max = min(half_dst, n_samples - 1 - t_s_int)
                    if d_k_min <= d_k_max:
                        lo_off = half_dst + d_k_min
                        hi_off = half_dst + d_k_max + 1
                        q_coords = src_coords[lo_off:hi_off]
                        w_slice = win[lo_off:hi_off]
                        dst_lo = t_s_int + d_k_min
                        dst_hi = t_s_int + d_k_max + 1
                        for ch in range(n_channels):
                            resampled = np.interp(q_coords, src_x, audio[ch, s_lo:s_hi], left=0.0, right=0.0)
                            synth[ch, dst_lo:dst_hi] += resampled.astype(np.float32) * w_slice
                        win_acc[dst_lo:dst_hi] += w_slice

            t_s += max(1.0, t1)

    # Release fundamental-band input buffer before finalizing output blend.
    audio_lp = None

    valid_mask = win_acc > 1e-3
    if not np.any(valid_mask):
        return audio.copy()

    synth[:, valid_mask] /= np.maximum(win_acc[valid_mask], 0.15)[None, :]
    del win_acc, valid_mask
    if synth_lp is not None and win_acc_lp is not None:
        lp_valid = win_acc_lp > 1e-3
        if np.any(lp_valid):
            synth_lp[:, lp_valid] /= np.maximum(win_acc_lp[lp_valid], 0.15)[None, :]
            synth += synth_lp
        synth_lp = None
        win_acc_lp = None
        del lp_valid

    alpha_voiced = voiced_sample_mask.astype(np.float32)
    fade_len = max(1, int(round(0.010 * float(sample_rate))))
    v_padded = np.concatenate(([False], voiced_sample_mask, [False]))
    v_starts = np.flatnonzero(v_padded[1:] & ~v_padded[:-1])
    v_ends = np.flatnonzero(~v_padded[1:] & v_padded[:-1])
    del v_padded, voiced_sample_mask
    for r_lo, r_hi in zip(v_starts, v_ends):
        seg_len = r_hi - r_lo
        if r_lo > 0:
            n_in = min(fade_len, seg_len)
            ramp_in = (0.5 * (1.0 - np.cos(np.pi * np.arange(n_in, dtype=np.float32) / float(n_in)))).astype(
                np.float32
            )
            alpha_voiced[r_lo : r_lo + n_in] = np.minimum(alpha_voiced[r_lo : r_lo + n_in], ramp_in)
        if r_hi < n_samples:
            n_out = min(fade_len, seg_len)
            ramp_out = (
                0.5 * (1.0 + np.cos(np.pi * np.arange(1, n_out + 1, dtype=np.float32) / float(n_out)))
            ).astype(np.float32)
            alpha_voiced[r_hi - n_out : r_hi] = np.minimum(alpha_voiced[r_hi - n_out : r_hi], ramp_out)

    # Blend in-place inside `synth` in bounded chunks to avoid allocating full-track temporaries.
    chunk_frames = 262144
    for offset in range(0, n_samples, chunk_frames):
        end = min(n_samples, offset + chunk_frames)
        a_slice = alpha_voiced[offset:end]
        synth[:, offset:end] *= a_slice[None, :]
        synth[:, offset:end] += audio[:, offset:end] * (1.0 - a_slice)[None, :]
    return np.ascontiguousarray(synth, dtype=np.float32)


def _limit_peaks(audio: np.ndarray, sample_rate: int) -> tuple[np.ndarray, float, float]:
    """Smooth lookahead soft-knee peak limiter (in-place, low-RAM) keeping peaks <= 0.95."""
    if audio.size == 0:
        return audio, 0.0, 0.0

    peak_before = float(np.max(np.abs(audio)))
    thresh = 0.89125  # -1.0 dBFS
    ceiling = 0.94406  # -0.5 dBFS
    if peak_before <= thresh:
        return audio, peak_before, peak_before

    abs_mix = np.max(np.abs(audio), axis=0).astype(np.float32)
    n = abs_mix.shape[0]

    # Fast O(N log L) dilated lookahead max-hold (~5 ms) so transients never slip ahead of gain reduction.
    look_len = max(1, min(n, int(round(0.005 * float(sample_rate)))))
    env = abs_mix.copy()
    shifted = np.empty_like(env)
    step = 1
    while step < look_len:
        shifted[:-step] = env[step:]
        shifted[-step:] = env[-1]
        np.maximum(env, shifted, out=env)
        step <<= 1
    del shifted

    # Smooth envelope with a padded boxcar using slice subtraction (zero int64 index arrays).
    smooth_len = max(1, min(n, int(round(0.006 * float(sample_rate)))))
    if smooth_len > 1 and n >= smooth_len:
        half_s = smooth_len // 2
        pad_right = smooth_len - 1 - half_s
        padded = np.pad(env, (half_s, pad_right), mode="edge")
        csum = np.empty(padded.shape[0] + 1, dtype=np.float64)
        csum[0] = 0.0
        np.cumsum(padded, dtype=np.float64, out=csum[1:])
        del padded
        smoothed = ((csum[smooth_len:] - csum[:-smooth_len]) / float(smooth_len)).astype(np.float32)
        del csum
        np.maximum(abs_mix, smoothed, out=env)
        del smoothed
    del abs_mix

    headroom = ceiling - thresh
    over = env > thresh
    gain = np.ones(n, dtype=np.float32)
    if np.any(over):
        env_over = env[over]
        target = thresh + headroom * np.tanh((env_over - thresh) / headroom)
        gain[over] = target / np.maximum(env_over, 1e-9)
    del env, over

    # Apply gain and hard safety ceiling in-place in chunks to avoid duplicating full-track float32 buffers.
    chunk_frames = 262144
    for offset in range(0, n, chunk_frames):
        end = min(n, offset + chunk_frames)
        audio[:, offset:end] *= gain[None, offset:end]
        np.clip(audio[:, offset:end], -ceiling, ceiling, out=audio[:, offset:end])
    del gain
    peak_after = float(np.max(np.abs(audio)))
    return np.ascontiguousarray(audio, dtype=np.float32), peak_before, peak_after


def _tune_audio_array(
    audio: np.ndarray,
    sample_rate: int,
    params: VocalTuneParams,
    *,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[np.ndarray, str, str, float]:
    """Run F0 tracking, key detection, scale quantization, and TD-PSOLA on `(channels, n_samples)` audio."""
    if audio.shape[0] == 1:
        mono = audio[0]
    else:
        mono = np.mean(audio, axis=0, dtype=np.float32)

    f0_hz, frame_rms, frame_centers, hop_sec = estimate_f0_yin(
        mono,
        sample_rate,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )

    voiced_ratio = float(np.mean(f0_hz > 0.0)) if f0_hz.size > 0 else 0.0
    detected_key = detect_musical_key(f0_hz, frame_rms, params.scale)
    applied_key = detected_key if params.key == "Auto" else params.key

    if f0_hz.size == 0 or voiced_ratio == 0.0:
        return audio.copy(), detected_key, applied_key, voiced_ratio

    ratios = _compute_target_ratios(
        f0_hz,
        applied_key=applied_key,
        scale=params.scale,
        retune_speed=params.retune_speed,
        correction_strength=params.correction_strength,
        transpose_semitones=params.transpose_semitones,
        hop_sec=hop_sec,
    )

    # Exact identity shortcut when correction_strength == 0 and transpose_semitones == 0.
    if params.correction_strength == 0.0 and params.transpose_semitones == 0:
        return audio.copy(), detected_key, applied_key, voiced_ratio

    tuned = _td_psola_synthesize(
        audio,
        sample_rate,
        f0_hz,
        ratios,
        frame_centers,
        hop_sec,
        preserve_formants=params.preserve_formants,
        mono=mono,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )
    return tuned, detected_key, applied_key, voiced_ratio


def vocal_tune_wav_to_file(
    src_path: Path,
    dest_path: Path,
    params: VocalTuneParams,
    *,
    max_bytes: int = 150 * 1024 * 1024,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> VocalTuneResult:
    """Pitch-correct an uncompressed PCM WAV file and write the tuned WAV atomically."""
    t_start = time.monotonic()
    _validate_params(params)
    _check_cancel_or_timeout(cancel_event, deadline_monotonic)

    audio, sample_rate = _read_wav_pcm_float(src_path, max_bytes=max_bytes)
    _check_cancel_or_timeout(cancel_event, deadline_monotonic)

    tuned, detected_key, applied_key, voiced_ratio = _tune_audio_array(
        audio,
        sample_rate,
        params,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )
    del audio
    limited, peak_before, peak_after = _limit_peaks(tuned, sample_rate)
    out_size = _write_wav_pcm16_atomic(
        dest_path,
        limited,
        sample_rate,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )

    duration_sec = round(limited.shape[1] / float(sample_rate), 3)
    channels_out = limited.shape[0]
    processing_ms = max(1, int(round((time.monotonic() - t_start) * 1000.0)))
    return VocalTuneResult(
        size_bytes=out_size,
        duration_sec=duration_sec,
        sample_rate=sample_rate,
        channels=channels_out,
        detected_key=detected_key,
        applied_key=applied_key,
        scale=params.scale,
        voiced_ratio=round(voiced_ratio, 4),
        peak_before_limit=round(peak_before, 5),
        peak_after_limit=round(peak_after, 5),
        processing_ms=processing_ms,
    )


def _accumulate_stem_inplace(mix: np.ndarray, stem: np.ndarray) -> None:
    """Accumulate `stem` into `mix` in-place without allocating full-track padded copies."""
    n = min(mix.shape[1], stem.shape[1])
    if n <= 0:
        return
    if stem.shape[0] == mix.shape[0]:
        mix[:, :n] += stem[:, :n]
    elif stem.shape[0] == 1:
        for ch in range(mix.shape[0]):
            mix[ch, :n] += stem[0, :n]
    else:
        mix[0, :n] += np.mean(stem[:, :n], axis=0, dtype=np.float32)


def vocal_tune_stems_remix_to_file(
    vocals_path: Path,
    drums_path: Path,
    bass_path: Path,
    other_path: Path,
    dest_path: Path,
    params: VocalTuneParams,
    *,
    max_bytes: int = 150 * 1024 * 1024,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> VocalTuneResult:
    """Tune only the vocals stem and sequentially remix drums, bass, and other with bounded peak RAM."""
    t_start = time.monotonic()
    _validate_params(params)
    _check_cancel_or_timeout(cancel_event, deadline_monotonic)

    # Validate all 4 stem headers up-front before decoding any PCM arrays.
    ch_v, n_v, sr_v = _probe_wav_pcm_header(vocals_path, max_bytes=max_bytes)
    ch_d, n_d, sr_d = _probe_wav_pcm_header(drums_path, max_bytes=max_bytes)
    ch_b, n_b, sr_b = _probe_wav_pcm_header(bass_path, max_bytes=max_bytes)
    ch_o, n_o, sr_o = _probe_wav_pcm_header(other_path, max_bytes=max_bytes)

    if sr_d != sr_v or sr_b != sr_v or sr_o != sr_v:
        raise AudioValidationError("All 4 stems must share the same sample rate for remixing")

    target_channels = max(ch_v, ch_d, ch_b, ch_o)
    target_samples = max(n_v, n_d, n_b, n_o)

    # Decode and tune ONLY vocals first, then release raw vocals immediately.
    vocals, sr_v_actual = _read_wav_pcm_float(vocals_path, max_bytes=max_bytes)
    if sr_v_actual != sr_v:
        raise AudioValidationError("Vocals stem sample rate changed unexpectedly")
    _check_cancel_or_timeout(cancel_event, deadline_monotonic)

    tuned_vocals, detected_key, applied_key, voiced_ratio = _tune_audio_array(
        vocals,
        sr_v,
        params,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )
    del vocals

    mix = np.zeros((target_channels, target_samples), dtype=np.float32)
    _accumulate_stem_inplace(mix, tuned_vocals)
    del tuned_vocals

    # Decode and accumulate drums, bass, and other one stem at a time to bound peak RAM.
    for stem_path in (drums_path, bass_path, other_path):
        _check_cancel_or_timeout(cancel_event, deadline_monotonic)
        stem_audio, stem_sr = _read_wav_pcm_float(stem_path, max_bytes=max_bytes)
        if stem_sr != sr_v:
            del stem_audio
            raise AudioValidationError("All 4 stems must share the same sample rate for remixing")
        if stem_audio.shape[1] > mix.shape[1]:
            stem_audio = stem_audio[:, : mix.shape[1]]
        _accumulate_stem_inplace(mix, stem_audio)
        del stem_audio

    limited, peak_before, peak_after = _limit_peaks(mix, sr_v)
    out_size = _write_wav_pcm16_atomic(
        dest_path,
        limited,
        sr_v,
        cancel_event=cancel_event,
        deadline_monotonic=deadline_monotonic,
    )

    duration_sec = round(limited.shape[1] / float(sr_v), 3)
    channels_out = limited.shape[0]
    processing_ms = max(1, int(round((time.monotonic() - t_start) * 1000.0)))
    return VocalTuneResult(
        size_bytes=out_size,
        duration_sec=duration_sec,
        sample_rate=sr_v,
        channels=channels_out,
        detected_key=detected_key,
        applied_key=applied_key,
        scale=params.scale,
        voiced_ratio=round(voiced_ratio, 4),
        peak_before_limit=round(peak_before, 5),
        peak_after_limit=round(peak_after, 5),
        processing_ms=processing_ms,
    )
