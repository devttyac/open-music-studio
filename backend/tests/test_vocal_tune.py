"""Black-box acceptance & regression tests for Vocal Tune DSP engine and API routes."""

from __future__ import annotations

import asyncio
import io
import math
import struct
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import select

from oms.audio import AudioValidationError
from oms.models import AuditEvent, Track, TrackStem, UsageQuota
from oms.vocal_tune import (
    SCALE_INTERVALS,
    VocalTuneParams,
    detect_musical_key,
    estimate_f0_yin,
    vocal_tune_stems_remix_to_file,
    vocal_tune_wav_to_file,
)
from tests.conftest import create_user_in_db, login_and_enroll_mfa


def _write_pcm_wav(
    path: Path,
    audio: np.ndarray,
    sample_rate: int = 48000,
    sampwidth: int = 2,
) -> Path:
    """Write `(channels, n_samples)` float32 audio in `[-1, 1]` to a WAV file."""
    arr = np.asarray(audio, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[None, :]
    n_channels = arr.shape[0]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(n_channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        clipped = np.clip(arr, -1.0, 1.0)
        if sampwidth == 1:
            pcm_u8 = np.round(clipped * 127.0 + 128.0).astype(np.uint8)
            wf.writeframes(np.ascontiguousarray(pcm_u8.T).tobytes())
        elif sampwidth == 2:
            pcm16 = np.round(clipped * 32767.0).astype("<i2")
            wf.writeframes(np.ascontiguousarray(pcm16.T).tobytes())
        elif sampwidth == 3:
            pcm24 = np.round(clipped * 8388607.0).astype("<i4")
            interleaved = np.ascontiguousarray(pcm24.T).reshape(-1)
            raw_i4 = interleaved.view(np.uint8).reshape(-1, 4)[:, :3]
            wf.writeframes(np.ascontiguousarray(raw_i4).tobytes())
        elif sampwidth == 4:
            pcm32 = np.round(clipped.astype(np.float64) * 2147483647.0).astype("<i4")
            wf.writeframes(np.ascontiguousarray(pcm32.T).tobytes())
        else:
            raise ValueError(f"Unsupported test sampwidth: {sampwidth}")
    path.write_bytes(buf.getvalue())
    return path


def _read_pcm16_wav(path: Path) -> tuple[np.ndarray, int]:
    """Read a 16-bit PCM WAV file into float32 `(channels, n_samples)` and sample_rate."""
    with wave.open(str(path), "rb") as wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        assert sampwidth == 2
        raw = wf.readframes(n_frames)
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    return np.ascontiguousarray(samples.reshape(-1, n_channels).T, dtype=np.float32), sample_rate


def _synth_harmonic_vocal(
    freq_hz: float,
    duration_sec: float = 0.8,
    sample_rate: int = 48000,
    amplitude: float = 0.5,
    channels: int = 1,
    formant_hz: float | None = None,
    formant_bw_hz: float = 180.0,
) -> np.ndarray:
    """Synthesize a rich harmonic vocal-like tone (optionally shaped around a vowel formant)."""
    n = int(round(duration_sec * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)
    sig = np.zeros(n, dtype=np.float64)
    nyquist = 0.45 * sample_rate
    for h in range(1, 20):
        fh = h * freq_hz
        if fh >= nyquist:
            break
        if formant_hz is not None:
            # Lorentzian resonance simulating a vocal tract formant peak + spectral tilt
            weight = (1.0 / (h ** 0.7)) * (
                1.0 / (1.0 + ((fh - formant_hz) / formant_bw_hz) ** 2)
            )
        else:
            weight = 1.0 / (h ** 1.15)
        sig += weight * np.sin(2.0 * np.pi * fh * t)

    max_val = float(np.max(np.abs(sig)))
    if max_val > 1e-9:
        sig = (sig / max_val) * amplitude

    # Gentle 10 ms attack/release envelope
    fade = min(n // 4, int(0.010 * sample_rate))
    if fade > 1:
        ramp = np.linspace(0.0, 1.0, fade)
        sig[:fade] *= ramp
        sig[-fade:] *= ramp[::-1]

    mono = sig.astype(np.float32)
    if channels == 1:
        return mono[None, :]
    return np.repeat(mono[None, :], channels, axis=0)


def _median_voiced_f0(audio: np.ndarray, sample_rate: int) -> float:
    mono = audio[0] if audio.shape[0] == 1 else np.mean(audio, axis=0)
    f0, _, _, _ = estimate_f0_yin(mono, sample_rate)
    voiced = f0[f0 > 0.0]
    assert voiced.size > 0, "Expected voiced frames in synthesized audio"
    # Trim edges to avoid attack/release boundary artifacts
    if voiced.size > 6:
        voiced = voiced[2:-2]
    return float(np.median(voiced))


def _cents_diff(freq_a: float, freq_b: float) -> float:
    return abs(1200.0 * math.log2(freq_a / freq_b))


def _spectral_centroid_hz(mono: np.ndarray, sample_rate: int, f_lo: float, f_hi: float) -> float:
    """Compute magnitude-weighted spectral centroid within `[f_lo, f_hi]`."""
    n = mono.shape[0]
    win = np.hanning(n)
    spec = np.abs(np.fft.rfft(mono * win))
    freqs = np.fft.rfftfreq(n, d=1.0 / float(sample_rate))
    mask = (freqs >= f_lo) & (freqs <= f_hi)
    mag = spec[mask]
    f_band = freqs[mask]
    denom = float(np.sum(mag))
    assert denom > 1e-9
    return float(np.sum(f_band * mag) / denom)


# ---------------------------------------------------------------------------
# L1/L2 DSP Engine Tests (Pure NumPy + Safe I/O)
# ---------------------------------------------------------------------------


def test_vocal_tune_pitch_snapping_accuracy(tmp_path: Path) -> None:
    """Off-key vocal pitches snap tightly to exact scale target frequencies."""
    sr = 48000
    # 425.0 Hz is ~60 cents flat of A4 (440.0 Hz) and ~39 cents sharp of G#4 (415.30 Hz).
    # In C Major (where G#4 is not in the scale), 425 Hz snaps cleanly to A4 (440.0 Hz).
    off_key = _synth_harmonic_vocal(425.0, duration_sec=0.8, sample_rate=sr)
    src = _write_pcm_wav(tmp_path / "offkey_a4.wav", off_key, sample_rate=sr)
    dst = tmp_path / "tuned_a4.wav"

    res = vocal_tune_wav_to_file(
        src,
        dst,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=0,
            preserve_formants=True,
        ),
    )
    assert res.applied_key == "C"
    assert res.scale == "Major"
    assert res.peak_after_limit <= 0.95

    out_audio, out_sr = _read_pcm16_wav(dst)
    assert out_sr == sr
    median_f0 = _median_voiced_f0(out_audio, out_sr)
    assert _cents_diff(median_f0, 440.0) < 15.0, f"Expected ~440 Hz, got {median_f0:.2f} Hz"

    # 270.0 Hz (~54 cents sharp of C4=261.626 Hz, closer to C4 than D4=293.665 Hz) -> C4
    sharp_c4 = _synth_harmonic_vocal(270.0, duration_sec=0.8, sample_rate=sr)
    src2 = _write_pcm_wav(tmp_path / "sharp_c4.wav", sharp_c4, sample_rate=sr)
    dst2 = tmp_path / "tuned_c4.wav"
    vocal_tune_wav_to_file(
        src2,
        dst2,
        VocalTuneParams(key="C", scale="Major", retune_speed=0.0, correction_strength=1.0),
    )
    out2, _ = _read_pcm16_wav(dst2)
    f0_c4 = _median_voiced_f0(out2, sr)
    assert _cents_diff(f0_c4, 261.6256) < 15.0, f"Expected ~261.63 Hz, got {f0_c4:.2f} Hz"


def test_vocal_tune_auto_detect_key(tmp_path: Path) -> None:
    """Auto-Detect Key identifies C Major and A Minor melodic phrases reliably."""
    sr = 44100
    # C Major triad + tonic reinforcement: C4, E4, G4, C4, G4, C4
    c_major_freqs = [261.63, 329.63, 392.00, 261.63, 392.00, 261.63]
    c_phrase = np.concatenate(
        [_synth_harmonic_vocal(f, duration_sec=0.35, sample_rate=sr) for f in c_major_freqs],
        axis=1,
    )
    f0_c, rms_c, _, _ = estimate_f0_yin(c_phrase[0], sr)
    assert detect_musical_key(f0_c, rms_c, "Major") == "C"

    src_c = _write_pcm_wav(tmp_path / "c_maj.wav", c_phrase, sample_rate=sr)
    res_c = vocal_tune_wav_to_file(
        src_c, tmp_path / "c_maj_out.wav", VocalTuneParams(key="Auto", scale="Major")
    )
    assert res_c.detected_key == "C"
    assert res_c.applied_key == "C"

    # A Minor phrase: A3, C4, E4, A3, E4, A3
    a_minor_freqs = [220.00, 261.63, 329.63, 220.00, 329.63, 220.00]
    a_phrase = np.concatenate(
        [_synth_harmonic_vocal(f, duration_sec=0.35, sample_rate=sr) for f in a_minor_freqs],
        axis=1,
    )
    f0_a, rms_a, _, _ = estimate_f0_yin(a_phrase[0], sr)
    assert detect_musical_key(f0_a, rms_a, "Minor") == "A"


@pytest.mark.parametrize(
    ("scale_name", "input_hz", "expected_hz"),
    [
        # C Major: {C, D, E, F, G, A, B} -> 318 Hz (~halfway between D#4=311.13 and E4=329.63) snaps to E4
        ("Major", 318.0, 329.6276),
        # C Minor: {C, D, D#, F, G, G#, A#} -> 318 Hz snaps to D#4 (311.13 Hz)
        ("Minor", 318.0, 311.1270),
        # Chromatic: all 12 semitones -> 315 Hz snaps to D#4 (311.13 Hz)
        ("Chromatic", 315.0, 311.1270),
        # C Pentatonic Major: {C, D, E, G, A} -> 352 Hz (near F4, absent from pentatonic) snaps to E4 (329.63) or G4 (392); 345 Hz snaps to E4
        ("Pentatonic Major", 345.0, 329.6276),
        # C Pentatonic Minor: {C, D#, F, G, A#} -> 336 Hz (E4 not in scale, F4=349.23 is closer than D#4=311.13) snaps to F4
        ("Pentatonic Minor", 336.0, 349.2282),
        # C Dorian: {C, D, D#, F, G, A, A#} -> 433 Hz (G#4 absent, A4=440.0 present) snaps to A4
        ("Dorian", 433.0, 440.0),
        # C Mixolydian: {C, D, E, F, G, A, A#} -> 472 Hz (B4 absent, A#4=466.16 present) snaps to A#4
        ("Mixolydian", 472.0, 466.1638),
    ],
)
def test_vocal_tune_all_seven_scales(
    tmp_path: Path, scale_name: str, input_hz: float, expected_hz: float
) -> None:
    """All 7 supported scales quantize pitches to their exact scale degrees."""
    assert scale_name in SCALE_INTERVALS
    sr = 48000
    wav_in = _synth_harmonic_vocal(input_hz, duration_sec=0.7, sample_rate=sr)
    src = _write_pcm_wav(tmp_path / f"in_{scale_name.replace(' ', '_')}.wav", wav_in, sample_rate=sr)
    dst = tmp_path / f"out_{scale_name.replace(' ', '_')}.wav"

    res = vocal_tune_wav_to_file(
        src,
        dst,
        VocalTuneParams(
            key="C",
            scale=scale_name,
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=0,
            preserve_formants=True,
        ),
    )
    assert res.scale == scale_name
    out_audio, _ = _read_pcm16_wav(dst)
    med_f0 = _median_voiced_f0(out_audio, sr)
    assert _cents_diff(med_f0, expected_hz) < 18.0, (
        f"Scale {scale_name}: expected {expected_hz:.2f} Hz from {input_hz:.2f} Hz, got {med_f0:.2f} Hz"
    )


@pytest.mark.parametrize("preserve_formants", [True, False])
def test_vocal_tune_downward_octave_shift_no_silent_gaps(
    tmp_path: Path, preserve_formants: bool
) -> None:
    """-5 st and -12 st downward shifts maintain tight RMS envelope stability with zero silent gaps."""
    sr = 48000
    wav_in = _synth_harmonic_vocal(440.0, duration_sec=1.0, sample_rate=sr, channels=2)
    src = _write_pcm_wav(tmp_path / f"oct_in_{preserve_formants}.wav", wav_in, sample_rate=sr)

    for shift_st, expected_hz in ((-5, 329.6276), (-12, 220.0)):
        dst = tmp_path / f"down_{shift_st}_{preserve_formants}.wav"
        vocal_tune_wav_to_file(
            src,
            dst,
            VocalTuneParams(
                key="C",
                scale="Major",
                retune_speed=0.0,
                correction_strength=1.0,
                transpose_semitones=shift_st,
                preserve_formants=preserve_formants,
            ),
        )
        out_audio, _ = _read_pcm16_wav(dst)
        assert out_audio.shape[0] == 2

        # Tight envelope stability check across every 50 ms chunk in [0.1s, 0.9s]
        interior = out_audio[0, int(0.1 * sr) : int(0.9 * sr)]
        overall_rms = float(np.sqrt(np.mean(interior ** 2)))
        assert overall_rms > 0.05
        chunk_len = int(0.05 * sr)
        for start in range(0, interior.shape[0] - chunk_len + 1, chunk_len):
            chunk_rms = float(np.sqrt(np.mean(interior[start : start + chunk_len] ** 2)))
            assert 0.55 * overall_rms <= chunk_rms <= 1.45 * overall_rms, (
                f"Envelope instability at shift={shift_st}st (preserve_formants={preserve_formants}): "
                f"chunk_rms={chunk_rms:.4f}, overall_rms={overall_rms:.4f}"
            )

        med_f0 = _median_voiced_f0(out_audio, sr)
        assert _cents_diff(med_f0, expected_hz) < 25.0, (
            f"Expected ~{expected_hz:.2f} Hz at {shift_st} st, got {med_f0:.2f} Hz"
        )


def test_vocal_tune_downward_octave_shift_preserve_formants_no_octave_ghosting(
    tmp_path: Path,
) -> None:
    """Regression: -12 st with preserve_formants=True must shift F0 down an octave without 440 Hz ghosting."""
    sr = 48000
    wav_in = _synth_harmonic_vocal(440.0, duration_sec=0.8, sample_rate=sr)
    src = _write_pcm_wav(tmp_path / "oct_ghost_in.wav", wav_in, sample_rate=sr)
    dst = tmp_path / "oct_ghost_out.wav"

    vocal_tune_wav_to_file(
        src,
        dst,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=-12,
            preserve_formants=True,
        ),
    )
    out_audio, _ = _read_pcm16_wav(dst)
    med_f0 = _median_voiced_f0(out_audio, sr)
    assert _cents_diff(med_f0, 220.0) < 25.0, (
        f"Octave ghosting at -12 st with preserve_formants=True: expected ~220.0 Hz, got {med_f0:.2f} Hz"
    )

    seg = out_audio[0, int(0.15 * sr) : int(0.65 * sr)]
    spec = np.abs(np.fft.rfft(seg * np.hanning(seg.shape[0])))
    freqs = np.fft.rfftfreq(seg.shape[0], d=1.0 / float(sr))
    a_220 = float(np.max(spec[(freqs >= 205.0) & (freqs <= 235.0)]))
    a_440 = float(np.max(spec[(freqs >= 425.0) & (freqs <= 455.0)]))
    assert a_220 > a_440, (
        f"Expected 220 Hz target fundamental to dominate 440 Hz ghost, got A(220)={a_220:.1f} vs A(440)={a_440:.1f}"
    )


def test_vocal_tune_formant_preservation_vs_resampling(tmp_path: Path) -> None:
    """preserve_formants=True keeps vocal tract spectral centroid near original; False shifts it."""
    sr = 48000
    # 220 Hz fundamental with a strong formant peak at 1000 Hz, shifted up +7 semitones (~329.63 Hz, ratio ~1.5x).
    # With preserve_formants=False, 1000 Hz formant shifts up toward ~1500 Hz;
    # With preserve_formants=True, spectral centroid stays near ~1000 Hz.
    signal = _synth_harmonic_vocal(
        220.0, duration_sec=0.8, sample_rate=sr, formant_hz=1000.0, formant_bw_hz=140.0
    )
    src = _write_pcm_wav(tmp_path / "formant_src.wav", signal, sample_rate=sr)
    dst_pres = tmp_path / "formant_preserved.wav"
    dst_shift = tmp_path / "formant_shifted.wav"

    vocal_tune_wav_to_file(
        src,
        dst_pres,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=7,
            preserve_formants=True,
        ),
    )
    vocal_tune_wav_to_file(
        src,
        dst_shift,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=7,
            preserve_formants=False,
        ),
    )

    audio_pres, _ = _read_pcm16_wav(dst_pres)
    audio_shift, _ = _read_pcm16_wav(dst_shift)

    # Confirm both shifted fundamental pitch up to ~329.63 Hz
    assert _cents_diff(_median_voiced_f0(audio_pres, sr), 329.6276) < 25.0
    assert _cents_diff(_median_voiced_f0(audio_shift, sr), 329.6276) < 25.0

    sl = slice(int(0.15 * sr), int(0.65 * sr))
    c_orig = _spectral_centroid_hz(signal[0, sl], sr, 600.0, 2600.0)
    c_pres = _spectral_centroid_hz(audio_pres[0, sl], sr, 600.0, 2600.0)
    c_shift = _spectral_centroid_hz(audio_shift[0, sl], sr, 600.0, 2600.0)

    assert abs(c_pres - c_orig) < 160.0, f"Formant shifted unexpectedly: orig={c_orig:.1f}, pres={c_pres:.1f}"
    assert c_shift > c_pres + 180.0, (
        f"Expected unpreserved formants to shift upward substantially: pres={c_pres:.1f}, shift={c_shift:.1f}"
    )


def test_vocal_tune_unvoiced_breaths_and_consonants_untouched(tmp_path: Path) -> None:
    """Quiet breaths (< -45 dBFS) and high-ZCR fricatives ('s'/'t'/'k') pass through clean."""
    sr = 48000
    rng = np.random.default_rng(12345)

    # 0.4s quiet breath (~ -52 dBFS)
    breath = (rng.normal(0.0, 0.0008, int(0.4 * sr))).astype(np.float32)[None, :]
    # 0.5s voiced vowel (440 Hz)
    vowel = _synth_harmonic_vocal(440.0, duration_sec=0.5, sample_rate=sr)
    # 0.4s high-frequency fricative 's' (alternating sign high-ZCR noise)
    raw_noise = rng.normal(0.0, 0.12, int(0.4 * sr))
    # High-pass via first difference so ZCR > 0.45
    fricative = np.diff(raw_noise, prepend=0.0).astype(np.float32)
    fricative = np.clip(fricative, -0.4, 0.4)[None, :]

    full = np.concatenate([breath, vowel, fricative], axis=1)
    src = _write_pcm_wav(tmp_path / "breath_vowel_s.wav", full, sample_rate=sr)
    dst = tmp_path / "breath_vowel_s_tuned.wav"

    vocal_tune_wav_to_file(
        src,
        dst,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=5,
            preserve_formants=True,
        ),
    )
    out_audio, _ = _read_pcm16_wav(dst)
    in_quantized, _ = _read_pcm16_wav(src)

    # Interior of breath [0.05s, 0.30s] and fricative [0.98s, 1.25s] (well outside 10 ms fade)
    breath_diff = float(np.max(np.abs(out_audio[0, int(0.05 * sr) : int(0.30 * sr)] - in_quantized[0, int(0.05 * sr) : int(0.30 * sr)])))
    fric_diff = float(np.max(np.abs(out_audio[0, int(0.98 * sr) : int(1.25 * sr)] - in_quantized[0, int(0.98 * sr) : int(1.25 * sr)])))
    assert breath_diff < 1e-4, f"Breath region was altered: max_diff={breath_diff}"
    assert fric_diff < 1e-4, f"Fricative consonant region was altered: max_diff={fric_diff}"


@pytest.mark.parametrize("sampwidth", [1, 3, 4])
def test_vocal_tune_pcm_8_24_32_bit_decoding(tmp_path: Path, sampwidth: int) -> None:
    """8-bit unsigned, 24-bit signed, and 32-bit signed PCM WAVs decode and tune accurately."""
    sr = 48000
    wav_in = _synth_harmonic_vocal(425.0, duration_sec=0.7, sample_rate=sr, channels=2)
    src = _write_pcm_wav(tmp_path / f"in_{sampwidth * 8}bit.wav", wav_in, sample_rate=sr, sampwidth=sampwidth)
    dst = tmp_path / f"out_{sampwidth * 8}bit.wav"

    res = vocal_tune_wav_to_file(
        src,
        dst,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
        ),
    )
    assert res.channels == 2
    out_audio, out_sr = _read_pcm16_wav(dst)
    assert out_sr == sr
    med_f0 = _median_voiced_f0(out_audio, out_sr)
    assert _cents_diff(med_f0, 440.0) < 20.0, f"{sampwidth*8}-bit PCM tuned to {med_f0:.2f} Hz"


def test_vocal_tune_short_clip_and_cpu_speed_benchmark(tmp_path: Path) -> None:
    """Short clips (< 64 ms) pass through cleanly; 60 s 48 kHz stereo vocal tunes within ~1-2 s on CPU."""
    sr = 48000
    # 30 ms clip (< 1024 decimated samples = 64 ms @ 16 kHz)
    short = _synth_harmonic_vocal(440.0, duration_sec=0.03, sample_rate=sr, channels=2)
    short_src = _write_pcm_wav(tmp_path / "short.wav", short, sample_rate=sr)
    short_dst = tmp_path / "short_out.wav"
    res_short = vocal_tune_wav_to_file(short_src, short_dst, VocalTuneParams())
    assert res_short.voiced_ratio == 0.0
    short_out, _ = _read_pcm16_wav(short_dst)
    assert short_out.shape == short.shape

    # 60-second 48 kHz stereo vocal CPU speed benchmark
    vocal_1s = _synth_harmonic_vocal(425.0, duration_sec=1.0, sample_rate=sr, channels=2)
    vocal_60s = np.tile(vocal_1s, (1, 60))
    src_60 = _write_pcm_wav(tmp_path / "vocal_60s.wav", vocal_60s, sample_rate=sr)
    dst_60 = tmp_path / "vocal_60s_tuned.wav"

    t0 = time.monotonic()
    res_60 = vocal_tune_wav_to_file(
        src_60,
        dst_60,
        VocalTuneParams(
            key="Auto",
            scale="Major",
            retune_speed=0.25,
            correction_strength=0.85,
            transpose_semitones=0,
            preserve_formants=True,
        ),
    )
    elapsed = time.monotonic() - t0
    assert res_60.duration_sec == pytest.approx(60.0, abs=0.05)
    assert elapsed < 2.5, f"60s vocal tune took {elapsed:.2f}s (expected ~1-2s on CPU)"


def test_vocal_tune_stems_remix_mono_stereo_mismatch_and_limiter(tmp_path: Path) -> None:
    """4-stem remix tunes only vocals, handles mono/stereo, rejects rate mismatch, and limits peaks."""
    sr = 48000
    dur = 0.7
    # Mono off-key vocal (425 Hz -> snapped to 440 Hz, then transposed +2 st -> ~493.88 Hz B4)
    vocals = _synth_harmonic_vocal(425.0, duration_sec=dur, sample_rate=sr, amplitude=0.35, channels=1)
    # Stereo accompaniment stems that must stay unshifted (e.g. 329.63 Hz E4 in 'other')
    n = vocals.shape[1]
    t = np.arange(n, dtype=np.float64) / float(sr)
    drums = (0.15 * np.sin(2.0 * np.pi * 75.0 * t)).astype(np.float32)
    bass = (0.20 * np.sin(2.0 * np.pi * 110.0 * t)).astype(np.float32)
    other = (0.25 * np.sin(2.0 * np.pi * 329.6276 * t)).astype(np.float32)

    v_path = _write_pcm_wav(tmp_path / "vocals.wav", vocals, sample_rate=sr)
    d_path = _write_pcm_wav(tmp_path / "drums.wav", np.stack([drums, drums]), sample_rate=sr)
    b_path = _write_pcm_wav(tmp_path / "bass.wav", np.stack([bass, bass]), sample_rate=sr)
    o_path = _write_pcm_wav(tmp_path / "other.wav", np.stack([other, other]), sample_rate=sr)
    mix_dst = tmp_path / "remixed.wav"

    res = vocal_tune_stems_remix_to_file(
        v_path,
        d_path,
        b_path,
        o_path,
        mix_dst,
        VocalTuneParams(
            key="C",
            scale="Major",
            retune_speed=0.0,
            correction_strength=1.0,
            transpose_semitones=2,
        ),
    )
    assert res.channels == 2
    assert res.peak_after_limit <= 0.95
    mixed, out_sr = _read_pcm16_wav(mix_dst)
    assert out_sr == sr and mixed.shape[0] == 2

    # Verify spectral presence of BOTH tuned vocals (~493.88 Hz) AND untouched 'other' (329.63 Hz),
    # while F#4 (~370 Hz, what 'other' would become if shifted +2 st) is negligible.
    sl = slice(int(0.1 * sr), int(0.6 * sr))
    seg = mixed[0, sl]
    freqs = np.fft.rfftfreq(seg.shape[0], d=1.0 / float(sr))
    spec = np.abs(np.fft.rfft(seg * np.hanning(seg.shape[0])))

    def _band_peak(target_hz: float) -> float:
        m = (freqs >= target_hz - 12.0) & (freqs <= target_hz + 12.0)
        return float(np.max(spec[m]))

    assert _band_peak(329.63) > 5.0 * _band_peak(370.0), "Accompaniment stem appears pitch-shifted"
    assert _band_peak(493.88) > 3.0 * _band_peak(370.0), "Tuned vocals did not reach target pitch"

    # Peak limiter clamps hot stems summing > 1.5 cleanly below 0.95 without wrapping
    hot = np.full((2, int(0.3 * sr)), 0.75, dtype=np.float32)
    hot_v = _write_pcm_wav(tmp_path / "hot_v.wav", hot, sample_rate=sr)
    hot_d = _write_pcm_wav(tmp_path / "hot_d.wav", hot, sample_rate=sr)
    hot_b = _write_pcm_wav(tmp_path / "hot_b.wav", hot, sample_rate=sr)
    hot_o = _write_pcm_wav(tmp_path / "hot_o.wav", hot, sample_rate=sr)
    hot_dst = tmp_path / "hot_mix.wav"
    hot_res = vocal_tune_stems_remix_to_file(hot_v, hot_d, hot_b, hot_o, hot_dst, VocalTuneParams())
    assert hot_res.peak_before_limit > 1.5
    assert hot_res.peak_after_limit <= 0.95
    hot_audio, _ = _read_pcm16_wav(hot_dst)
    assert float(np.min(hot_audio)) >= 0.0, "Positive hot mix wrapped negative!"
    assert float(np.max(np.abs(hot_audio))) <= 0.95

    # Sample-rate mismatch rejected with AudioValidationError
    bad_sr_drums = _write_pcm_wav(tmp_path / "drums_44k.wav", np.stack([drums, drums]), sample_rate=44100)
    with pytest.raises(AudioValidationError, match="same sample rate"):
        vocal_tune_stems_remix_to_file(
            v_path, bad_sr_drums, b_path, o_path, tmp_path / "bad_sr.wav", VocalTuneParams()
        )


def test_vocal_tune_safety_guards_and_cancellation(tmp_path: Path) -> None:
    """Rejects symlinks, corrupt WAVs, invalid params, and honors cancellation/deadlines."""
    sr = 48000
    good = _write_pcm_wav(
        tmp_path / "good.wav", _synth_harmonic_vocal(440.0, duration_sec=0.5, sample_rate=sr), sr
    )

    sym = tmp_path / "sym.wav"
    sym.symlink_to(good)
    with pytest.raises(AudioValidationError, match="symlink"):
        vocal_tune_wav_to_file(sym, tmp_path / "sym_out.wav", VocalTuneParams())

    corrupt = tmp_path / "corrupt.wav"
    corrupt.write_bytes(b"RIFF\x00\x00\x00\x00not-a-valid-wav")
    with pytest.raises(AudioValidationError):
        vocal_tune_wav_to_file(corrupt, tmp_path / "corrupt_out.wav", VocalTuneParams())

    with pytest.raises(AudioValidationError):
        vocal_tune_wav_to_file(
            good, tmp_path / "bad_param.wav", VocalTuneParams(transpose_semitones=15)
        )

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(TimeoutError):
        vocal_tune_wav_to_file(
            good, tmp_path / "cancel_out.wav", VocalTuneParams(), cancel_event=cancelled
        )
    assert not (tmp_path / "cancel_out.wav").exists()

    with pytest.raises(TimeoutError):
        vocal_tune_wav_to_file(
            good,
            tmp_path / "expired_out.wav",
            VocalTuneParams(),
            deadline_monotonic=time.monotonic() - 1.0,
        )
    assert not (tmp_path / "expired_out.wav").exists()


# ---------------------------------------------------------------------------
# L3 API Route Tests (/api/tracks/{id}/vocal-tune & /api/seeds/{id}/vocal-tune)
# ---------------------------------------------------------------------------


async def _create_ready_track_via_worker(
    ac,
    ctx: dict,
    worker_headers: dict[str, str],
    wav_bytes: bytes,
    *,
    with_stems: bool = False,
) -> str:
    job_resp = await ac.post(
        "/api/jobs",
        json={
            "workspace_id": ctx["workspace_id"],
            "job_type": "text2music",
            "mode": "simple",
            "caption": "Vocal test track",
            "duration": 20,
        },
        headers=ctx["headers"],
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = job_resp.json()["job_ids"][0]
    assert (await ac.get("/api/worker/jobs/next?worker_id=w1", headers=worker_headers)).status_code == 200
    comp = await ac.post(
        f"/api/worker/jobs/{job_id}/complete",
        data={"worker_id": "w1", "gpu_infer_ms": "400", "upload_ms": "40"},
        files={"audio": ("vocal.wav", wav_bytes, "audio/wav")},
        headers={**worker_headers, "X-Worker-ID": "w1"},
    )
    assert comp.status_code == 200, comp.text
    track_id = comp.json()["track_id"]

    if with_stems:
        split_resp = await ac.post(
            f"/api/tracks/{track_id}/stems",
            json={"force": False},
            headers=ctx["headers"],
        )
        assert split_resp.status_code == 202, split_resp.text
        split_job_id = split_resp.json()["id"]
        nxt = await ac.get("/api/worker/jobs/next?worker_id=w1", headers=worker_headers)
        assert nxt.status_code == 200
        assert nxt.json()["job_id"] == split_job_id
        for stem in ("vocals", "drums", "bass", "other"):
            up = await ac.put(
                f"/api/worker/jobs/{split_job_id}/artifact/{stem}?worker_id=w1",
                content=wav_bytes,
                headers={**worker_headers, "content-type": "audio/wav"},
            )
            assert up.status_code == 200, up.text
        done = await ac.post(
            f"/api/worker/jobs/{split_job_id}/complete",
            json={"worker_id": "w1", "gpu_infer_ms": 300, "upload_ms": 30},
            headers=worker_headers,
        )
        assert done.status_code == 200, done.text

    return track_id


@pytest.mark.asyncio
async def test_vocal_tune_track_and_seed_routes_full_lifecycle(
    app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await create_user_in_db(app, email="alice@example.com", password="AlicePassword123!", role="user")
    await create_user_in_db(app, email="bob@example.com", password="BobPassword1234!", role="user")

    alice, alice_ctx = await login_and_enroll_mfa(app, "alice@example.com", "AlicePassword123!")
    bob, bob_ctx = await login_and_enroll_mfa(app, "bob@example.com", "BobPassword1234!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}

    try:
        sr = 48000
        wav_path = _write_pcm_wav(
            tmp_path / "offkey_vocal.wav",
            _synth_harmonic_vocal(425.0, duration_sec=0.7, sample_rate=sr, channels=2),
            sample_rate=sr,
        )
        wav_bytes = wav_path.read_bytes()

        # 1. Full-mix track without stems returns 409 STEMS_REQUIRED unless allow_full_track=True
        track_id = await _create_ready_track_via_worker(
            alice, alice_ctx, worker_headers, wav_bytes, with_stems=False
        )
        blocked = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={"key": "C", "scale": "Major"},
            headers=alice_ctx["headers"],
        )
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"]["code"] == "STEMS_REQUIRED"

        # 2. Invalid Pydantic input rejected (422)
        bad_req = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={"key": "C", "scale": "Major", "transpose_semitones": 24, "allow_full_track": True},
            headers=alice_ctx["headers"],
        )
        assert bad_req.status_code == 422

        # 3. Direct full-track tuning succeeds (201), creates candidate, serves peaks, A/B commit & discard
        cand_resp = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={
                "key": "C",
                "scale": "Major",
                "retune_speed": 0.0,
                "correction_strength": 1.0,
                "transpose_semitones": 0,
                "preserve_formants": True,
                "allow_full_track": True,
                "create_candidate": True,
            },
            headers=alice_ctx["headers"],
        )
        assert cand_resp.status_code == 201, cand_resp.text
        cand = cand_resp.json()
        assert cand["operation"] == "vocal_tune"
        assert cand["status"] == "candidate"
        assert cand["engine_id"] == "oms-dsp-vocal-tune"
        assert cand["parent_track_id"] == track_id
        assert cand["source_mode"] == "full_track"
        assert cand["applied_key"] == "C"
        assert cand["scale"] == "Major"

        peaks_resp = await alice.get(f"/api/tracks/{cand['id']}/peaks", headers=alice_ctx["headers"])
        assert peaks_resp.status_code == 200

        # Non-ready candidate cannot be vocal-tuned again (409)
        non_ready = await alice.post(
            f"/api/tracks/{cand['id']}/vocal-tune",
            json={"allow_full_track": True},
            headers=alice_ctx["headers"],
        )
        assert non_ready.status_code == 409

        # Commit candidate -> ready
        commit_resp = await alice.post(
            f"/api/tracks/{cand['id']}/commit-candidate", headers=alice_ctx["headers"]
        )
        assert commit_resp.status_code == 200, commit_resp.text
        assert commit_resp.json()["status"] == "ready"

        # Create another candidate and discard it -> discarded
        cand2_resp = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={"key": "A", "scale": "Minor", "allow_full_track": True, "create_candidate": True},
            headers=alice_ctx["headers"],
        )
        assert cand2_resp.status_code == 201
        discard_resp = await alice.post(
            f"/api/tracks/{cand2_resp.json()['id']}/discard-candidate",
            headers=alice_ctx["headers"],
        )
        assert discard_resp.status_code == 200
        assert discard_resp.json()["status"] == "discarded"

        # 3b. create_candidate=False creates ready track directly and emits both job_update & track_ready SSE
        sse_events: list[tuple[str, str, dict]] = []
        orig_publish = app.state.sse_broker.publish
        monkeypatch.setattr(
            app.state.sse_broker,
            "publish",
            lambda uid, evt, data: (sse_events.append((uid, evt, data)), orig_publish(uid, evt, data))[1],
        )
        direct_ready_resp = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={
                "key": "C",
                "scale": "Major",
                "allow_full_track": True,
                "create_candidate": False,
            },
            headers=alice_ctx["headers"],
        )
        assert direct_ready_resp.status_code == 201, direct_ready_resp.text
        direct_ready = direct_ready_resp.json()
        assert direct_ready["status"] == "ready"
        user_events = [(evt, d) for uid, evt, d in sse_events if uid == alice_ctx["user_id"]]
        assert any(
            evt == "job_update" and d.get("track_id") == direct_ready["id"] and d.get("status") == "completed"
            for evt, d in user_events
        )
        assert any(
            evt == "track_ready" and d.get("track_id") == direct_ready["id"] and d.get("operation") == "vocal_tune"
            for evt, d in user_events
        )
        monkeypatch.undo()

        # 4. Track with 4 stems auto-remixes cleanly without needing allow_full_track
        stem_track_id = await _create_ready_track_via_worker(
            alice, alice_ctx, worker_headers, wav_bytes, with_stems=True
        )
        async with app.state.session_factory() as db:
            stems_before = (
                await db.execute(select(TrackStem).where(TrackStem.track_id == stem_track_id))
            ).scalars().all()
            assert len(stems_before) == 4
            prev_access = {s.stem_name: s.last_accessed_at for s in stems_before}

        remix_resp = await alice.post(
            f"/api/tracks/{stem_track_id}/vocal-tune",
            json={"key": "Auto", "scale": "Major", "allow_full_track": False},
            headers=alice_ctx["headers"],
        )
        assert remix_resp.status_code == 201, remix_resp.text
        remix_data = remix_resp.json()
        assert remix_data["source_mode"] == "stems_remix"
        assert remix_data["status"] == "candidate"

        async with app.state.session_factory() as db:
            stems_after = (
                await db.execute(select(TrackStem).where(TrackStem.track_id == stem_track_id))
            ).scalars().all()
            for s in stems_after:
                assert s.last_accessed_at >= prev_access[s.stem_name]

        # 5. Seeds vocal-tune endpoint creates non-destructive seed
        up_seed = await alice.post(
            "/api/seeds",
            data={"title": "Raw Vocal Seed", "workspace_id": alice_ctx["workspace_id"], "source_type": "upload"},
            files={"file": ("raw_seed.wav", wav_bytes, "audio/wav")},
            headers=alice_ctx["headers"],
        )
        assert up_seed.status_code == 201, up_seed.text
        seed_id = up_seed.json()["id"]

        tuned_seed_resp = await alice.post(
            f"/api/seeds/{seed_id}/vocal-tune",
            json={
                "key": "C",
                "scale": "Dorian",
                "retune_speed": 0.1,
                "correction_strength": 0.9,
                "transpose_semitones": -12,
                "preserve_formants": True,
                "title": "Octave Down Dorian Seed",
            },
            headers=alice_ctx["headers"],
        )
        assert tuned_seed_resp.status_code == 201, tuned_seed_resp.text
        tuned_seed = tuned_seed_resp.json()
        assert tuned_seed["id"] != seed_id
        assert tuned_seed["parent_seed_id"] == seed_id
        assert tuned_seed["source_type"] == "vocal_tune"
        assert tuned_seed["title"] == "Octave Down Dorian Seed"
        assert tuned_seed["applied_key"] == "C"
        assert tuned_seed["scale"] == "Dorian"

        # Original seed still intact and streamable
        assert (await alice.get(f"/api/seeds/{seed_id}/audio", headers=alice_ctx["headers"])).status_code == 200
        assert (
            await alice.get(f"/api/seeds/{tuned_seed['id']}/audio", headers=alice_ctx["headers"])
        ).status_code == 200

        # 6. Anti-IDOR (Bob gets 404 on Alice's track and seed)
        assert (
            await bob.post(
                f"/api/tracks/{track_id}/vocal-tune",
                json={"allow_full_track": True},
                headers=bob_ctx["headers"],
            )
        ).status_code == 404
        assert (
            await bob.post(
                f"/api/seeds/{seed_id}/vocal-tune",
                json={"key": "C"},
                headers=bob_ctx["headers"],
            )
        ).status_code == 404

        # 7. Tamper-evident audit events logged
        async with app.state.session_factory() as db:
            actions = (await db.execute(select(AuditEvent.action))).scalars().all()
            assert "track.vocal_tuned" in actions
            assert "seed.vocal_tuned" in actions

        # 8. Timeout (504) on both track and seed vocal-tune cleans up partial/temp files
        import oms.routers.seeds as seeds_router
        import oms.routers.tracks as tracks_router

        async def _fake_timeout_wait_for(coro, timeout=None):
            if asyncio.iscoroutine(coro):
                coro.close()
            raise asyncio.TimeoutError()

        monkeypatch.setattr(tracks_router.asyncio, "wait_for", _fake_timeout_wait_for)
        timed_out = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={"allow_full_track": True},
            headers=alice_ctx["headers"],
        )
        assert timed_out.status_code == 504
        monkeypatch.undo()

        seed_dir = app.state.settings.storage_root / "seeds" / alice_ctx["user_id"]
        files_before_seed_timeout = sorted(p.name for p in seed_dir.rglob("*")) if seed_dir.exists() else []
        monkeypatch.setattr(seeds_router.asyncio, "wait_for", _fake_timeout_wait_for)
        seed_timed_out = await alice.post(
            f"/api/seeds/{seed_id}/vocal-tune",
            json={"key": "C"},
            headers=alice_ctx["headers"],
        )
        assert seed_timed_out.status_code == 504
        monkeypatch.undo()
        files_after_seed_timeout = sorted(p.name for p in seed_dir.rglob("*")) if seed_dir.exists() else []
        assert files_after_seed_timeout == files_before_seed_timeout

        # 9. Feature flag can_use_covers=False blocks seed vocal-tune with 403, quota=0 blocks with 429
        async with app.state.session_factory() as db:
            q = (
                await db.execute(select(UsageQuota).where(UsageQuota.user_id == alice_ctx["user_id"]))
            ).scalar_one()
            q.can_use_covers = False
            await db.commit()
        forbidden_seed = await alice.post(
            f"/api/seeds/{seed_id}/vocal-tune",
            json={"key": "C"},
            headers=alice_ctx["headers"],
        )
        assert forbidden_seed.status_code == 403

        async with app.state.session_factory() as db:
            q = (
                await db.execute(select(UsageQuota).where(UsageQuota.user_id == alice_ctx["user_id"]))
            ).scalar_one()
            q.can_use_covers = True
            q.storage_quota_mb = 0
            await db.commit()
        over_quota_track = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={"allow_full_track": True},
            headers=alice_ctx["headers"],
        )
        assert over_quota_track.status_code == 429
        over_quota_seed = await alice.post(
            f"/api/seeds/{seed_id}/vocal-tune",
            json={"key": "C"},
            headers=alice_ctx["headers"],
        )
        assert over_quota_seed.status_code == 429

        # 10. Corrupt source WAV on disk maps to 422
        async with app.state.session_factory() as db:
            q = (
                await db.execute(select(UsageQuota).where(UsageQuota.user_id == alice_ctx["user_id"]))
            ).scalar_one()
            q.storage_quota_mb = 1024
            tr = (await db.execute(select(Track).where(Track.id == track_id))).scalar_one()
            corrupt_path = app.state.settings.storage_root / tr.audio_wav_path
            corrupt_path.write_bytes(b"corrupt-not-wav")
            await db.commit()
        corrupt_resp = await alice.post(
            f"/api/tracks/{track_id}/vocal-tune",
            json={"allow_full_track": True},
            headers=alice_ctx["headers"],
        )
        assert corrupt_resp.status_code == 422
    finally:
        await alice.aclose()
        await bob.aclose()
