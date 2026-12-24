"""Shared pytest fixtures for Open Music Studio backend L1-L3 tests."""

from __future__ import annotations

import io
import math
import os
import secrets
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pyotp
import pytest
import pytest_asyncio
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select

from oms.auth import ensure_user_defaults
from oms.config import Settings
from oms.main import create_app
from oms.models import User, Workspace
from oms.security import hash_password

BACKEND_DIR = Path(__file__).resolve().parents[1]
WIKI_DIR = BACKEND_DIR.parent / "docs" / "wiki"


def run_alembic_upgrade(database_url: str) -> None:
    """Apply real Alembic migrations (`upgrade head`) to the target database."""
    alembic_cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url)
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        alembic_command.upgrade(alembic_cfg, "head")
    finally:
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


def generate_wav_bytes(
    duration_sec: float = 3.0,
    sample_rate: int = 44100,
    freq_hz: float = 440.0,
    channels: int = 1,
) -> bytes:
    """Generate a valid PCM WAV audio payload in memory."""
    n_frames = int(duration_sec * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(16000 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
            packed = struct.pack("<h", val)
            frames.extend(packed * channels)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def generate_wav_with_metadata_bytes(duration_sec: float = 3.0) -> bytes:
    """Generate a real WAV file with embedded INFO metadata tags via ffmpeg."""
    raw = generate_wav_bytes(duration_sec=duration_sec, sample_rate=44100, channels=1)
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "src.wav"
        dst = Path(td) / "tagged.wav"
        src.write_bytes(raw)
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(src),
                "-metadata",
                "title=SecretTestTitle",
                "-metadata",
                "artist=LeakyArtistTag",
                "-metadata",
                "comment=SensitiveMetadataComment",
                "-c:a",
                "pcm_s16le",
                str(dst),
            ],
            capture_output=True,
            text=True,
            shell=False,
            check=True,
        )
        assert proc.returncode == 0
        return dst.read_bytes()


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    db_path = tmp_path / "oms_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    storage_dir = tmp_path / "storage"
    run_alembic_upgrade(db_url)
    return Settings(
        app_env="testing",
        database_url=db_url,
        storage_root=storage_dir,
        wiki_root=WIKI_DIR,
        session_secret=secrets.token_hex(32),
        worker_bearer_token=secrets.token_urlsafe(48),
        cookie_secure=False,
        cookie_samesite="lax",
        worker_lease_seconds=30,
        rate_limit_max_attempts=5,
        rate_limit_window_seconds=900,
        enable_background_tasks=False,
        asof_spool_dir="",
    )


@pytest_asyncio.fixture
async def app(test_settings: Settings):
    application = create_app(test_settings)
    async with application.router.lifespan_context(application):
        yield application


@pytest_asyncio.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


async def create_user_in_db(
    app,
    *,
    email: str,
    password: str,
    display_name: str = "Studio User",
    role: str = "user",
) -> tuple[User, Workspace]:
    async with app.state.session_factory() as db:
        user = User(
            email=email.lower(),
            display_name=display_name,
            password_hash=hash_password(password),
            role=role,
            is_active=True,
            mfa_required=True,
        )
        db.add(user)
        await db.flush()
        _, ws = await ensure_user_defaults(db, user, app.state.settings)
        await db.commit()
        await db.refresh(user)
        await db.refresh(ws)
        return user, ws


async def login_and_enroll_mfa(
    app,
    email: str,
    password: str,
) -> tuple[httpx.AsyncClient, dict[str, Any]]:
    """Create a dedicated HTTP client for a user, log in, enroll TOTP MFA, and return auth bundle."""
    transport = httpx.ASGITransport(app=app)
    ac = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    resp = await ac.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    login_data = resp.json()
    csrf = login_data["csrf_token"]
    headers = {"X-CSRF-Token": csrf}

    setup_resp = await ac.post("/api/auth/mfa/setup", headers=headers)
    assert setup_resp.status_code == 200, setup_resp.text
    secret = setup_resp.json()["secret_manual"]

    code = pyotp.TOTP(secret).now()
    verify_resp = await ac.post(
        "/api/auth/mfa/verify-enroll",
        json={"code": code},
        headers=headers,
    )
    assert verify_resp.status_code == 200, verify_resp.text
    verify_data = verify_resp.json()
    rotated_csrf = verify_data["csrf_token"]
    assert rotated_csrf and rotated_csrf != csrf
    headers = {"X-CSRF-Token": rotated_csrf}

    ws_resp = await ac.get("/api/workspaces")
    assert ws_resp.status_code == 200, ws_resp.text
    workspace_id = ws_resp.json()[0]["id"]

    return ac, {
        "user_id": login_data["user_id"],
        "csrf": rotated_csrf,
        "headers": headers,
        "totp_secret": secret,
        "recovery_codes": verify_data["recovery_codes"],
        "workspace_id": workspace_id,
    }


async def get_default_workspace_id(app, user_id: str) -> str:
    async with app.state.session_factory() as db:
        ws = (
            await db.execute(select(Workspace).where(Workspace.owner_user_id == user_id).limit(1))
        ).scalar_one()
        return ws.id
