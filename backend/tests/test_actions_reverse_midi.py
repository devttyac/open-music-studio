"""Tests for Phase 2 PR #2: Reverse Audio (/reverse) and Audio-to-MIDI (/midi) unit & API routes."""

from __future__ import annotations

import io
import math
import struct
import sys
import threading
import time
import wave
from pathlib import Path

import pytest
from sqlalchemy import select

from oms.audio import AudioValidationError, reverse_wav_bytes
from oms.midi import MidiNote, encode_smf_type0, extract_notes_cpu_fallback, transcribe_wav_to_midi
from oms.models import AuditEvent, Track, UsageQuota

from tests.conftest import (
    create_user_in_db,
    login_and_enroll_mfa,
)


def _make_tone_wav(freq_hz: float = 440.0, duration_sec: float = 0.6, sample_rate: int = 22050) -> bytes:
    buf = io.BytesIO()
    nframes = int(sample_rate * duration_sec)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [
            int(16000.0 * math.sin(2.0 * math.pi * freq_hz * (i / float(sample_rate))))
            for i in range(nframes)
        ]
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def test_reverse_wav_bytes_exact_samples_and_symlink_refusal(tmp_path: Path) -> None:
    wav_path = tmp_path / "ramp.wav"
    samples_in = [0, 1000, 2000, 3000, -4000, 5000]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(struct.pack(f"<{len(samples_in)}h", *samples_in))
    wav_path.write_bytes(buf.getvalue())

    out_bytes, dur = reverse_wav_bytes(wav_path)
    assert dur == round(len(samples_in) / 48000.0, 3)
    with wave.open(io.BytesIO(out_bytes), "rb") as rwf:
        raw = rwf.readframes(rwf.getnframes())
    samples_out = list(struct.unpack(f"<{len(samples_in)}h", raw))
    assert samples_out == list(reversed(samples_in))

    sym = tmp_path / "link.wav"
    sym.symlink_to(wav_path)
    with pytest.raises(AudioValidationError, match="symlink"):
        reverse_wav_bytes(sym)

    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not a wav file at all")
    with pytest.raises(AudioValidationError):
        reverse_wav_bytes(bad)


def test_encode_smf_type0_and_440hz_midi_detection(tmp_path: Path) -> None:
    smf = encode_smf_type0([MidiNote(0.0, 0.5, 60, 100), MidiNote(0.5, 1.0, 64, 90)], bpm=120, track_name="Test")
    assert smf.startswith(b"MThd\x00\x00\x00\x06\x00\x00\x00\x01")
    assert b"MTrk" in smf
    assert smf.endswith(b"\x00\xFF\x2F\x00")

    tone_path = tmp_path / "a4.wav"
    tone_path.write_bytes(_make_tone_wav(440.0, duration_sec=0.6))
    midi_bytes, engine, note_count = transcribe_wav_to_midi(tone_path, bpm=120, track_name="A4")
    assert midi_bytes.startswith(b"MThd")
    assert engine in {"oms-cpu-pitch-v1", "basic-pitch-onnx"}
    assert note_count >= 1
    assert b"\x90\x45" in midi_bytes
    # Non-finite and extreme finite (1e308) timestamps handled safely without OverflowError
    smf_clean = encode_smf_type0(
        [
            MidiNote(float("nan"), 1.0, 60, 90),
            MidiNote(0.0, float("inf"), 62, 90),
            MidiNote(1e308, 1e308 + 1.0, 65, 90),
            MidiNote(0.0, 0.5, 64, 90),
        ],
        bpm=120,
    )
    assert smf_clean.startswith(b"MThd")
    assert b"\x90\x40" in smf_clean

    # 3s 48kHz tone transcribes quickly and respects cooperative cancellation
    tone_48k = tmp_path / "a4_48k.wav"
    tone_48k.write_bytes(_make_tone_wav(440.0, duration_sec=3.0, sample_rate=48000))
    t0 = time.monotonic()
    midi_48k, _, count_48k = transcribe_wav_to_midi(tone_48k, bpm=120)
    assert midi_48k.startswith(b"MThd") and count_48k >= 1
    assert (time.monotonic() - t0) < 3.0

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(TimeoutError):
        extract_notes_cpu_fallback(tone_48k, cancel_event=cancelled)


def test_basic_pitch_path_guards_and_subprocess_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib.util
    import os
    import signal
    import stat
    import subprocess
    import oms.audio as audio_mod
    import oms.midi as midi_mod

    monkeypatch.setenv("SESSION_SECRET", "top-secret-session-value")
    monkeypatch.setenv("WORKER_BEARER_TOKEN", "top-secret-worker-token")

    # 1. Truncated WAV (data_pos + payload > len(raw_bytes)) rejected cleanly
    valid_wav = _make_tone_wav(440.0, duration_sec=0.3)
    trunc_wav = tmp_path / "trunc.wav"
    trunc_wav.write_bytes(valid_wav[:-20])
    with pytest.raises(AudioValidationError, match="Truncated"):
        transcribe_wav_to_midi(trunc_wav)

    # 2. Subprocess-only Basic Pitch: non-dotted find_spec, -I, minimal env, 0700 dir / 0400 WAV, cleaned up
    captured: dict[str, object] = {}
    seen_find_spec: list[str] = []
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: (seen_find_spec.append(name), object() if name == "basic_pitch" else None)[1],
    )

    def _fake_run_subproc(cmd, *, timeout, max_stdout_bytes, max_stderr_bytes, env):
        wav_arg = Path(cmd[-1])
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env or {})
        captured["dir_mode"] = stat.S_IMODE(os.stat(wav_arg.parent).st_mode)
        captured["wav_mode"] = stat.S_IMODE(os.stat(wav_arg).st_mode)
        captured["wav_dir"] = wav_arg.parent
        captured["timeout"] = timeout
        captured["max_stdout_bytes"] = max_stdout_bytes
        captured["max_stderr_bytes"] = max_stderr_bytes
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="onnx boom")

    monkeypatch.setattr(midi_mod, "_run_media_subprocess", _fake_run_subproc)

    real_wav = tmp_path / "real.wav"
    real_wav.write_bytes(valid_wav)
    sym_wav = tmp_path / "sym.wav"
    sym_wav.symlink_to(real_wav)

    # Symlink refused BEFORE subprocess is ever called
    with pytest.raises(AudioValidationError, match="symlink"):
        transcribe_wav_to_midi(sym_wav)
    assert captured == {}

    # Non-zero exit maps cleanly to AudioValidationError (HTTP 422), uses non-dotted find_spec, cleans temp dir
    with pytest.raises(AudioValidationError, match="Basic Pitch"):
        transcribe_wav_to_midi(real_wav)
    assert seen_find_spec == ["basic_pitch"]
    assert captured["cmd"][1] == "-I"  # type: ignore[index]
    assert captured["dir_mode"] == 0o700
    assert captured["wav_mode"] == 0o400
    assert not Path(captured["wav_dir"]).exists()  # type: ignore[arg-type]
    env_seen = captured["env"]
    assert "SESSION_SECRET" not in env_seen  # type: ignore[operator]
    assert "WORKER_BEARER_TOKEN" not in env_seen  # type: ignore[operator]
    assert env_seen["OMP_NUM_THREADS"] == "1"  # type: ignore[index]
    assert env_seen["ORT_NUM_THREADS"] == "1"  # type: ignore[index]

    # Exit code 3 (unavailable inside -I) falls back cleanly to CPU extractor
    monkeypatch.setattr(
        midi_mod,
        "_run_media_subprocess",
        lambda cmd, **kw: subprocess.CompletedProcess(args=cmd, returncode=3, stdout="", stderr=""),
    )
    fb_midi, fb_engine, _ = transcribe_wav_to_midi(real_wav)
    assert fb_midi.startswith(b"MThd") and fb_engine == "oms-cpu-pitch-v1"

    # Valid JSON note list clamps extreme finite timestamps/pitch/amp (1e308) and skips non-finite
    monkeypatch.setattr(
        midi_mod,
        "_run_media_subprocess",
        lambda cmd, **kw: subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout='[[0.1, 0.5, 69, 0.8], [1e308, 1e308, 1e308, 1e308], [NaN, 1.0, 60, 0.5]]',
            stderr="",
        ),
    )
    ok_midi, ok_engine, ok_count = transcribe_wav_to_midi(real_wav)
    assert ok_midi.startswith(b"MThd") and ok_engine == "basic-pitch-onnx" and ok_count == 2

    # TimeoutExpired maps cleanly to TimeoutError
    def _raise_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1.0)

    monkeypatch.setattr(midi_mod, "_run_media_subprocess", _raise_timeout)
    with pytest.raises(TimeoutError, match="Basic Pitch"):
        transcribe_wav_to_midi(real_wav)

    # 3. _run_media_subprocess enforces minimal env, start_new_session, killpg on timeout & stdout cap
    killed_pgids: list[tuple[int, int]] = []
    real_killpg = os.killpg
    monkeypatch.setattr(
        os,
        "killpg",
        lambda pgid, sig: (killed_pgids.append((pgid, sig)), real_killpg(pgid, sig)),
    )
    probe_proc = audio_mod._run_media_subprocess(
        [sys.executable, "-I", "-c", "import json,os; print(json.dumps(sorted(os.environ.keys())))"],
        timeout=5.0,
    )
    assert probe_proc.returncode == 0
    assert "SESSION_SECRET" not in probe_proc.stdout
    assert "WORKER_BEARER_TOKEN" not in probe_proc.stdout

    with pytest.raises(subprocess.TimeoutExpired):
        audio_mod._run_media_subprocess(
            [sys.executable, "-I", "-c", "import time; time.sleep(10)"],
            timeout=0.5,
        )
    assert any(sig == signal.SIGKILL for _, sig in killed_pgids)

    killed_pgids.clear()
    with pytest.raises(AudioValidationError, match="stdout exceeded"):
        audio_mod._run_media_subprocess(
            [sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(b'x' * 50000)"],
            timeout=5.0,
            max_stdout_bytes=1024,
        )
    assert any(sig == signal.SIGKILL for _, sig in killed_pgids)


@pytest.mark.asyncio
async def test_reverse_and_midi_routes_idor_quota_and_audit(app) -> None:
    await create_user_in_db(app, email="alice@example.com", password="AlicePassword123!", role="user")
    await create_user_in_db(app, email="bob@example.com", password="BobPassword1234!", role="user")

    alice, alice_ctx = await login_and_enroll_mfa(app, "alice@example.com", "AlicePassword123!")
    bob, bob_ctx = await login_and_enroll_mfa(app, "bob@example.com", "BobPassword1234!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}

    try:
        wav_bytes = _make_tone_wav(440.0, duration_sec=0.6)
        job_resp = await alice.post(
            "/api/jobs",
            json={
                "workspace_id": alice_ctx["workspace_id"],
                "job_type": "text2music",
                "mode": "simple",
                "caption": "Simple A4 tone",
                "duration": 20,
            },
            headers=alice_ctx["headers"],
        )
        assert job_resp.status_code == 202
        job_id = job_resp.json()["job_ids"][0]
        assert (await alice.get("/api/worker/jobs/next?worker_id=w1", headers=worker_headers)).status_code == 200
        comp = await alice.post(
            f"/api/worker/jobs/{job_id}/complete",
            data={"worker_id": "w1", "gpu_infer_ms": "500", "upload_ms": "50"},
            files={"audio": ("tone.wav", wav_bytes, "audio/wav")},
            headers={**worker_headers, "X-Worker-ID": "w1"},
        )
        assert comp.status_code == 200
        track_id = comp.json()["track_id"]

        # Reverse track succeeds (201), links lineage, serves peaks, writes audit
        rev = await alice.post(f"/api/tracks/{track_id}/reverse", headers=alice_ctx["headers"])
        assert rev.status_code == 201, rev.text
        rev_data = rev.json()
        assert rev_data["operation"] == "reverse"
        assert rev_data["parent_track_id"] == track_id
        assert rev_data["engine_id"] == "oms-dsp-reverse"
        peaks = await alice.get(f"/api/tracks/{rev_data['id']}/peaks", headers=alice_ctx["headers"])
        assert peaks.status_code == 200

        # Export MIDI succeeds (200, audio/midi, nosniff, MThd)
        midi = await alice.post(f"/api/tracks/{track_id}/midi", headers=alice_ctx["headers"])
        assert midi.status_code == 200, midi.text
        assert midi.headers["content-type"].startswith("audio/midi")
        assert midi.headers.get("x-content-type-options") == "nosniff"
        assert midi.content.startswith(b"MThd")
        assert int(midi.headers.get("x-oms-midi-notes", "0")) >= 1

        # Invalid & missing stem handling
        assert (
            await alice.post(f"/api/tracks/{track_id}/midi?stem=kazoo", headers=alice_ctx["headers"])
        ).status_code == 400
        assert (
            await alice.post(f"/api/tracks/{track_id}/midi?stem=vocals", headers=alice_ctx["headers"])
        ).status_code == 404

        # Cross-user IDOR denied (404)
        assert (await bob.post(f"/api/tracks/{track_id}/reverse", headers=bob_ctx["headers"])).status_code == 404
        assert (await bob.post(f"/api/tracks/{track_id}/midi", headers=bob_ctx["headers"])).status_code == 404

        # Audit events recorded
        async with app.state.session_factory() as db:
            actions = (await db.execute(select(AuditEvent.action))).scalars().all()
            assert "track.reversed" in actions
            assert "track.midi_exported" in actions

        # Storage quota enforcement blocks reverse with 429
        async with app.state.session_factory() as db:
            q = (
                await db.execute(select(UsageQuota).where(UsageQuota.user_id == alice_ctx["user_id"]))
            ).scalar_one()
            q.storage_quota_mb = 0
            await db.commit()
        over_quota = await alice.post(f"/api/tracks/{track_id}/reverse", headers=alice_ctx["headers"])
        assert over_quota.status_code == 429

        # Non-ready (candidate) tracks return 409 on both /reverse and /midi
        async with app.state.session_factory() as db:
            tr = (await db.execute(select(Track).where(Track.id == track_id))).scalar_one()
            tr.status = "candidate"
            await db.commit()
        assert (await alice.post(f"/api/tracks/{track_id}/reverse", headers=alice_ctx["headers"])).status_code == 409
        assert (await alice.post(f"/api/tracks/{track_id}/midi", headers=alice_ctx["headers"])).status_code == 409
    finally:
        await alice.aclose()
        await bob.aclose()
