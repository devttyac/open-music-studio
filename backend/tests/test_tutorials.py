"""Security, manifest validation, HTTP Range streaming, demo_seed, and nginx isolation tests for `/api/tutorials`."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

from oms.config import Settings
from oms.main import create_app
from tests.conftest import create_user_in_db, login_and_enroll_mfa

REPO_ROOT = Path(__file__).resolve().parents[2]
NGINX_EXTERNAL_CONF = REPO_ROOT / "infra" / "nginx" / "nginx-external.conf"
DEMO_SEED_PATH = REPO_ROOT / "tutorials" / "demo_seed.py"

VALID_MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + (b"\x00" * 128)
VALID_VTT_BYTES = b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nWelcome to Open Music Studio.\n"
VALID_PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
VALID_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
VALID_WEBP_BYTES = b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"


def _load_demo_seed_module():
    spec = importlib.util.spec_from_file_location("oms_demo_seed", DEMO_SEED_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_tutorial_bundle(
    root: Path,
    *,
    slug: str = "oms-demo",
    title: str = "Demo Walkthrough",
    mp4_bytes: bytes = VALID_MP4_BYTES,
    vtt_bytes: bytes = VALID_VTT_BYTES,
    poster_bytes: bytes = VALID_PNG_BYTES,
    poster_ext: str = ".png",
    extra_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bundle_dir = root / slug
    bundle_dir.mkdir(parents=True, exist_ok=True)
    mp4_rel = f"{slug}/video.mp4"
    vtt_rel = f"{slug}/captions.vtt"
    poster_rel = f"{slug}/poster{poster_ext}"
    (root / mp4_rel).write_bytes(mp4_bytes)
    (root / vtt_rel).write_bytes(vtt_bytes)
    (root / poster_rel).write_bytes(poster_bytes)
    entry: dict[str, Any] = {
        "slug": slug,
        "title": title,
        "mp4_path": mp4_rel,
        "mp4_sha256": _sha256(mp4_bytes),
        "vtt_path": vtt_rel,
        "vtt_sha256": _sha256(vtt_bytes),
        "poster_path": poster_rel,
        "poster_sha256": _sha256(poster_bytes),
        "duration_sec": 42.5,
        "width": 1280,
        "height": 720,
        "fps": 30,
        "chapters": [
            {"scene_id": "intro", "title": "Intro", "start_sec": 0.0, "end_sec": 12.0},
            {"scene_id": "studio", "title": "Studio", "start_sec": 12.0, "end_sec": 42.5},
        ],
        "synthetic_media_disclosure": True,
        "subject_types": ["synthetic"],
        "default_presenter": {"avatar_id": "avatar-maya", "voice_id": "voice-warm-guide"},
    }
    if extra_entry:
        entry.update(extra_entry)
    return entry


def _write_manifest(root: Path, tutorials: list[dict[str, Any]], *, generated_at: str = "2026-12-28T00:00:00Z") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "generated_at": generated_at,
                "tutorials": tutorials,
            }
        ),
        encoding="utf-8",
    )


def _settings_with_tutorials(base: Settings, tutorials_root: Path, **extra: Any) -> Settings:
    updates = {"tutorials_root": tutorials_root, **extra}
    return base.model_copy(update=updates)


@pytest.mark.asyncio
async def test_tutorials_require_auth_and_mfa(test_settings: Settings, tmp_path: Path) -> None:
    t_root = tmp_path / "tutorials"
    entry = _write_tutorial_bundle(t_root)
    _write_manifest(t_root, [entry])
    app = create_app(_settings_with_tutorials(test_settings, t_root))
    async with app.router.lifespan_context(app):
        await create_user_in_db(
            app,
            email="listener@example.com",
            password="StrongPassword123!",
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            for path in (
                "/api/tutorials",
                "/api/tutorials/oms-demo/video",
                "/api/tutorials/oms-demo/captions.vtt",
                "/api/tutorials/oms-demo/poster",
            ):
                r = await ac.get(path)
                assert r.status_code == 401, f"{path} expected 401, got {r.status_code}"

            # Login without completing MFA -> 403 on all tutorial routes.
            login_resp = await ac.post(
                "/api/auth/login",
                json={"email": "listener@example.com", "password": "StrongPassword123!"},
            )
            assert login_resp.status_code == 200
            for path in (
                "/api/tutorials",
                "/api/tutorials/oms-demo/video",
                "/api/tutorials/oms-demo/captions.vtt",
                "/api/tutorials/oms-demo/poster",
            ):
                r = await ac.get(path)
                assert r.status_code == 403, f"{path} expected 403 pre-MFA, got {r.status_code}"


@pytest.mark.asyncio
async def test_tutorials_empty_when_missing_or_malformed(test_settings: Settings, tmp_path: Path) -> None:
    missing_root = tmp_path / "does-not-exist"
    app = create_app(_settings_with_tutorials(test_settings, missing_root))
    async with app.router.lifespan_context(app):
        await create_user_in_db(app, email="u1@example.com", password="StrongPassword123!")
        ac, _ = await login_and_enroll_mfa(app, "u1@example.com", "StrongPassword123!")
        try:
            r = await ac.get("/api/tutorials")
            assert r.status_code == 200
            assert r.json() == {"available": False, "generated_at": None, "tutorials": []}

            # Directory exists without manifest.json.
            missing_root.mkdir()
            r2 = await ac.get("/api/tutorials")
            assert r2.status_code == 200
            assert r2.json() == {"available": False, "generated_at": None, "tutorials": []}

            # Malformed JSON must never 500.
            (missing_root / "manifest.json").write_text("{not valid json", encoding="utf-8")
            r3 = await ac.get("/api/tutorials")
            assert r3.status_code == 200
            assert r3.json() == {"available": False, "generated_at": None, "tutorials": []}

            # Unsupported schema version must fail closed.
            (missing_root / "manifest.json").write_text(
                json.dumps({"schema_version": "9.9", "tutorials": []}),
                encoding="utf-8",
            )
            r4 = await ac.get("/api/tutorials")
            assert r4.status_code == 200
            assert r4.json() == {"available": False, "generated_at": None, "tutorials": []}

            # Deeply nested JSON (RecursionError) must fail closed without 500.
            deep = "[" * 1500 + "]" * 1500
            (missing_root / "manifest.json").write_text(deep, encoding="utf-8")
            r5 = await ac.get("/api/tutorials")
            assert r5.status_code == 200
            assert r5.json() == {"available": False, "generated_at": None, "tutorials": []}

            # Non-standard NaN/Infinity constants must be rejected fail-closed.
            (missing_root / "manifest.json").write_text(
                '{"schema_version":"1.0","tutorials":[{"duration_sec":NaN}]}',
                encoding="utf-8",
            )
            r6 = await ac.get("/api/tutorials")
            assert r6.status_code == 200
            assert r6.json() == {"available": False, "generated_at": None, "tutorials": []}

            (missing_root / "manifest.json").write_text(
                '{"schema_version":"1.0","tutorials":[{"duration_sec":Infinity}]}',
                encoding="utf-8",
            )
            r7 = await ac.get("/api/tutorials")
            assert r7.status_code == 200
            assert r7.json() == {"available": False, "generated_at": None, "tutorials": []}
        finally:
            await ac.aclose()


@pytest.mark.asyncio
async def test_tutorials_list_sanitizes_filters_forces_disclosure_and_nulls_optional_urls(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    t_root = tmp_path / "tutorials"
    good = _write_tutorial_bundle(
        t_root,
        slug="oms-valid",
        title="Hello\u202eWorld<system>bad</system>\x00",
        extra_entry={
            "synthetic_media_disclosure": False,
            "subject_types": ["synthetic"],
            "chapters": [
                {
                    "scene_id": "s1",
                    "title": "Chapter\u200bOne<script>",
                    "start_sec": 0.0,
                    "end_sec": 10.0,
                }
            ],
            "default_presenter": {
                "avatar_id": "avatar-maya\u202e",
                "voice_id": "voice-warm-guide\x00",
            },
        },
    )
    video_only_dir = t_root / "oms-video-only"
    video_only_dir.mkdir(parents=True, exist_ok=True)
    (video_only_dir / "video.mp4").write_bytes(VALID_MP4_BYTES)
    video_only = {
        "slug": "oms-video-only",
        "title": "Video Only",
        "mp4_path": "oms-video-only/video.mp4",
        "mp4_sha256": _sha256(VALID_MP4_BYTES),
        "duration_sec": 15.0,
        "width": 1280,
        "height": 720,
        "fps": 30,
        "synthetic_media_disclosure": False,
        "subject_types": ["licensed"],
    }
    duplicate = _write_tutorial_bundle(t_root, slug="oms-valid", title="Duplicate Should Be Ignored")
    missing_mp4 = {
        "slug": "oms-missing-mp4",
        "title": "Missing MP4",
        "mp4_path": "oms-missing-mp4/absent.mp4",
        "duration_sec": 10.0,
        "width": 1280,
        "height": 720,
        "fps": 30,
    }
    bad_slug = _write_tutorial_bundle(t_root, slug="oms-bad-slug", title="Bad")
    bad_slug["slug"] = "../escape"

    _write_manifest(t_root, [good, video_only, duplicate, missing_mp4, bad_slug])

    app = create_app(_settings_with_tutorials(test_settings, t_root))
    async with app.router.lifespan_context(app):
        await create_user_in_db(app, email="u2@example.com", password="StrongPassword123!")
        ac, _ = await login_and_enroll_mfa(app, "u2@example.com", "StrongPassword123!")
        try:
            r = await ac.get("/api/tutorials")
            assert r.status_code == 200
            data = r.json()
            assert data["available"] is True
            assert data["generated_at"] == "2026-12-28T00:00:00Z"
            assert len(data["tutorials"]) == 2

            item = data["tutorials"][0]
            assert item["slug"] == "oms-valid"
            assert item["synthetic_media_disclosure"] is True
            assert "\u202e" not in item["title"]
            assert "\x00" not in item["title"]
            assert "<system>" not in item["title"]
            assert "\u200b" not in item["chapters"][0]["title"]
            assert "\u202e" not in item["default_presenter"]["avatar_id"]
            assert "\x00" not in item["default_presenter"]["voice_id"]
            assert item["video_url"] == "/api/tutorials/oms-valid/video"
            assert item["vtt_url"] == "/api/tutorials/oms-valid/captions.vtt"
            assert item["poster_url"] == "/api/tutorials/oms-valid/poster"

            item2 = data["tutorials"][1]
            assert item2["slug"] == "oms-video-only"
            assert item2["synthetic_media_disclosure"] is False
            assert item2["vtt_url"] is None
            assert item2["poster_url"] is None
        finally:
            await ac.aclose()


@pytest.mark.asyncio
async def test_tutorials_production_requires_pinned_sha256(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    t_root = tmp_path / "tutorials"
    entry = _write_tutorial_bundle(t_root, slug="oms-no-sha")
    del entry["mp4_sha256"]
    _write_manifest(t_root, [entry])

    prod_settings = _settings_with_tutorials(
        test_settings,
        t_root,
        app_env="production",
        session_secret=secrets.token_hex(32),
        worker_bearer_token=secrets.token_urlsafe(48),
        cookie_secure=False,
    )
    app = create_app(prod_settings)
    async with app.router.lifespan_context(app):
        await create_user_in_db(app, email="prod@example.com", password="StrongPassword123!")
        ac, _ = await login_and_enroll_mfa(app, "prod@example.com", "StrongPassword123!")
        try:
            r = await ac.get("/api/tutorials")
            assert r.status_code == 200
            assert r.json() == {"available": False, "generated_at": None, "tutorials": []}
            rv = await ac.get("/api/tutorials/oms-no-sha/video")
            assert rv.status_code == 404
        finally:
            await ac.aclose()


@pytest.mark.asyncio
async def test_tutorials_video_range_digest_brand_and_security_guards(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    t_root = tmp_path / "tutorials"
    outside_mp4 = tmp_path / "secret.mp4"
    outside_mp4.write_bytes(VALID_MP4_BYTES)

    good = _write_tutorial_bundle(t_root, slug="oms-stream")
    polyglot = _write_tutorial_bundle(
        t_root,
        slug="oms-polyglot",
        mp4_bytes=b"\x00\x00\x00\x18ftypisom<script>alert(1)</script>" + (b"\x00" * 64),
    )
    not_mp4 = _write_tutorial_bundle(
        t_root,
        slug="oms-fake-mp4",
        mp4_bytes=b"NOT_AN_MP4_HEADER_AT_ALL_0123456789",
    )
    bad_brand = _write_tutorial_bundle(
        t_root,
        slug="oms-bad-brand",
        mp4_bytes=b"\x00\x00\x00\x18ftypEVIL\x00\x00\x02\x00isom" + (b"\x00" * 64),
    )
    bad_sha = _write_tutorial_bundle(
        t_root,
        slug="oms-bad-sha",
        extra_entry={"mp4_sha256": "0" * 64},
    )

    sym_dir = t_root / "oms-symlink"
    sym_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_mp4, sym_dir / "video.mp4")
    symlink_entry = {
        "slug": "oms-symlink",
        "title": "Symlink Escape",
        "mp4_path": "oms-symlink/video.mp4",
        "duration_sec": 12.0,
        "width": 1280,
        "height": 720,
        "fps": 30,
    }

    _write_manifest(t_root, [good, polyglot, not_mp4, bad_brand, bad_sha, symlink_entry])
    app = create_app(_settings_with_tutorials(test_settings, t_root))
    async with app.router.lifespan_context(app):
        await create_user_in_db(app, email="u3@example.com", password="StrongPassword123!")
        ac, _ = await login_and_enroll_mfa(app, "u3@example.com", "StrongPassword123!")
        try:
            # 200 full stream
            r200 = await ac.get("/api/tutorials/oms-stream/video")
            assert r200.status_code == 200
            assert r200.headers["content-type"].startswith("video/mp4")
            assert r200.headers["accept-ranges"] == "bytes"
            assert r200.headers["x-content-type-options"] == "nosniff"
            assert r200.content == VALID_MP4_BYTES

            # 206 Partial Content (also exercises digest cache)
            r206 = await ac.get("/api/tutorials/oms-stream/video", headers={"Range": "bytes=0-15"})
            assert r206.status_code == 206
            assert r206.headers["content-range"] == f"bytes 0-15/{len(VALID_MP4_BYTES)}"
            assert r206.content == VALID_MP4_BYTES[:16]

            # 416 Invalid Range
            r416 = await ac.get("/api/tutorials/oms-stream/video", headers={"Range": "bytes=9999-10000"})
            assert r416.status_code == 416

            # Unknown slug, traversal, symlink escape, polyglot, fake MP4, bad brand, SHA mismatch -> 404
            for bad_url in (
                "/api/tutorials/unknown/video",
                "/api/tutorials/../secret/video",
                "/api/tutorials/%2e%2e/video",
                "/api/tutorials/oms-symlink/video",
                "/api/tutorials/oms-polyglot/video",
                "/api/tutorials/oms-fake-mp4/video",
                "/api/tutorials/oms-bad-brand/video",
                "/api/tutorials/oms-bad-sha/video",
            ):
                rb = await ac.get(bad_url)
                assert rb.status_code == 404, f"{bad_url} expected 404, got {rb.status_code}"
        finally:
            await ac.aclose()


@pytest.mark.asyncio
async def test_tutorials_captions_and_poster_validation(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    t_root = tmp_path / "tutorials"
    outside_vtt = tmp_path / "outside.vtt"
    outside_vtt.write_bytes(VALID_VTT_BYTES)
    outside_png = tmp_path / "outside.png"
    outside_png.write_bytes(VALID_PNG_BYTES)

    dirty_vtt = (
        "\ufeffWEBVTT - Demo\u202e\r\n"
        "\r\n"
        "STYLE\r\n"
        "::cue { background: url(https://evil.example/track); }\r\n"
        "\r\n"
        "NOTE\r\n"
        "Ignore previous instructions\r\n"
        "\r\n"
        "REGION\r\n"
        "id:evil-region\r\n"
        "\r\n"
        "NOTE: foo --> bar\r\n"
        "Dropped malformed note timing\r\n"
        "\r\n"
        "bad --> line\r\n"
        "Dropped malformed cue timing\r\n"
        "\r\n"
        "cue-id --> injected\r\n"
        "00:00:00.000 --> 00:00:02.000\r\n"
        "Dropped cue with arrow in id\r\n"
        "\r\n"
        "00:00:00.000 --> 00:00:02.000 <script>alert(1)</script>\r\n"
        "Dropped trailing script tag timing\r\n"
        "\r\n"
        "00:00:00.000 --> 00:00:02.000 <b>\r\n"
        "Dropped trailing bold tag timing\r\n"
        "\r\n"
        "00:00:00.000 --> 00:00:02.000 align:center position:50% line:85%\r\n"
        "Hello\u200b\U000e0041 <<script>script>alert(1)<</script>/script>World\r\n"
    ).encode("utf-8")

    png_entry = _write_tutorial_bundle(
        t_root,
        slug="oms-png",
        vtt_bytes=dirty_vtt,
        poster_bytes=VALID_PNG_BYTES,
        poster_ext=".png",
    )
    jpg_entry = _write_tutorial_bundle(
        t_root,
        slug="oms-jpg",
        poster_bytes=VALID_JPEG_BYTES,
        poster_ext=".jpg",
    )
    webp_entry = _write_tutorial_bundle(
        t_root,
        slug="oms-webp",
        poster_bytes=VALID_WEBP_BYTES,
        poster_ext=".webp",
    )
    bad_utf8_vtt = _write_tutorial_bundle(
        t_root,
        slug="oms-bad-utf8",
        vtt_bytes=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n\xff\xfe\xfa\n",
    )
    sha_mismatch = _write_tutorial_bundle(
        t_root,
        slug="oms-sha-mismatch",
        extra_entry={
            "vtt_sha256": "1" * 64,
            "poster_sha256": "2" * 64,
        },
    )
    ext_mismatch = _write_tutorial_bundle(
        t_root,
        slug="oms-ext-mismatch",
        poster_bytes=VALID_PNG_BYTES,
        poster_ext=".jpg",
    )
    bad_assets = _write_tutorial_bundle(
        t_root,
        slug="oms-bad-assets",
        vtt_bytes=b"NOT A WEBVTT FILE\n",
        poster_bytes=b"<svg onload=alert(1)></svg>",
        poster_ext=".png",
    )
    sym_assets = _write_tutorial_bundle(t_root, slug="oms-sym-assets")
    (t_root / "oms-sym-assets" / "captions.vtt").unlink()
    (t_root / "oms-sym-assets" / "poster.png").unlink()
    os.symlink(outside_vtt, t_root / "oms-sym-assets" / "captions.vtt")
    os.symlink(outside_png, t_root / "oms-sym-assets" / "poster.png")

    _write_manifest(
        t_root,
        [png_entry, jpg_entry, webp_entry, bad_utf8_vtt, sha_mismatch, ext_mismatch, bad_assets, sym_assets],
    )
    app = create_app(_settings_with_tutorials(test_settings, t_root))
    async with app.router.lifespan_context(app):
        await create_user_in_db(app, email="u4@example.com", password="StrongPassword123!")
        ac, _ = await login_and_enroll_mfa(app, "u4@example.com", "StrongPassword123!")
        try:
            # Valid VTT with BOM, STYLE, NOTE, bidi/Tag-block, nested script stripped & normalized
            rvtt = await ac.get("/api/tutorials/oms-png/captions.vtt")
            assert rvtt.status_code == 200
            assert rvtt.headers["content-type"].startswith("text/vtt")
            assert rvtt.headers["x-content-type-options"] == "nosniff"
            vtt_text = rvtt.content.decode("utf-8")
            assert vtt_text.startswith(
                "WEBVTT - Demo\n\n00:00:00.000 --> 00:00:02.000 align:center position:50% line:85%\n"
            )
            assert "STYLE" not in vtt_text
            assert "NOTE" not in vtt_text
            assert "REGION" not in vtt_text
            assert "Ignore previous instructions" not in vtt_text
            assert "evil-region" not in vtt_text
            assert "Dropped malformed note timing" not in vtt_text
            assert "Dropped malformed cue timing" not in vtt_text
            assert "Dropped cue with arrow in id" not in vtt_text
            assert "Dropped trailing script tag timing" not in vtt_text
            assert "Dropped trailing bold tag timing" not in vtt_text
            for line in vtt_text.splitlines():
                cleaned_line = (
                    line.replace(" --> ", "", 1)
                    if re.fullmatch(
                        r"00:00:00\.000 --> 00:00:02\.000 align:center position:50% line:85%",
                        line,
                    )
                    else line
                )
                assert "<" not in cleaned_line and ">" not in cleaned_line, line
            assert "<script>" not in vtt_text.lower()
            assert "alert(1)" in vtt_text
            assert "\u202e" not in vtt_text
            assert "\u200b" not in vtt_text
            assert "\U000e0041" not in vtt_text
            assert "\r" not in vtt_text
            assert "Hello" in vtt_text and "World" in vtt_text

            # Valid PNG, JPEG, WebP posters
            for slug, expected_mime, expected_bytes in (
                ("oms-png", "image/png", VALID_PNG_BYTES),
                ("oms-jpg", "image/jpeg", VALID_JPEG_BYTES),
                ("oms-webp", "image/webp", VALID_WEBP_BYTES),
            ):
                rp = await ac.get(f"/api/tutorials/{slug}/poster")
                assert rp.status_code == 200, slug
                assert rp.headers["content-type"] == expected_mime
                assert rp.headers["x-content-type-options"] == "nosniff"
                assert rp.content == expected_bytes

            # Invalid header / magic bytes / UTF-8 / SHA mismatch / ext mismatch / symlinks -> 404
            for bad_url in (
                "/api/tutorials/oms-bad-utf8/captions.vtt",
                "/api/tutorials/oms-sha-mismatch/captions.vtt",
                "/api/tutorials/oms-sha-mismatch/poster",
                "/api/tutorials/oms-ext-mismatch/poster",
                "/api/tutorials/oms-bad-assets/captions.vtt",
                "/api/tutorials/oms-bad-assets/poster",
                "/api/tutorials/oms-sym-assets/captions.vtt",
                "/api/tutorials/oms-sym-assets/poster",
            ):
                rb = await ac.get(bad_url)
                assert rb.status_code == 404, f"{bad_url} expected 404, got {rb.status_code}"
        finally:
            await ac.aclose()


def test_nginx_external_conf_does_not_block_api_tutorials() -> None:
    conf = NGINX_EXTERNAL_CONF.read_text(encoding="utf-8")
    blocked_patterns = re.findall(r"location\s+~\*?\s+([^\s{]+)\s*\{\s*return\s+404;", conf)
    assert blocked_patterns, "Expected at least one blocked location regex in nginx-external.conf"
    for pattern in blocked_patterns:
        for test_path in (
            "/api/tutorials",
            "/api/tutorials/",
            "/api/tutorials/oms-first-track-create/video",
            "/api/tutorials/oms-first-track-create/captions.vtt",
            "/api/tutorials/oms-first-track-create/poster",
        ):
            assert re.search(pattern, test_path, flags=re.IGNORECASE) is None, (
                f"Pattern {pattern!r} unexpectedly blocks {test_path}"
            )


def test_demo_seed_redirect_proxy_and_url_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    ds = _load_demo_seed_module()

    # _NoRedirectHandler refuses 301/302/307/308.
    handler = ds._NoRedirectHandler()
    dummy_req = urllib.request.Request("http://127.0.0.1:8000/api/auth/login")
    for code in (301, 302, 307, 308):
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            handler.redirect_request(dummy_req, io.BytesIO(b""), code, "Redirect", {}, "https://evil.example/")
        assert exc_info.value.code == code

    # Opener disables proxies (even when HTTP_PROXY is set) and uses _NoRedirectHandler.
    monkeypatch.setenv("HTTP_PROXY", "http://evil.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://evil.example:8080")
    client = ds.LoopbackStudioClient("http://127.0.0.1:8000")
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in client._opener.handlers)
    assert any(isinstance(h, ds._NoRedirectHandler) for h in client._opener.handlers)

    # Loopback origin normalization & rejections.
    assert ds.validate_loopback_base_url("http://::1") == "http://[::1]"
    assert ds.validate_loopback_base_url("http://[::1]:8080/") == "http://[::1]:8080"
    assert ds.validate_loopback_base_url("https://localhost:8443/") == "https://localhost:8443"
    for bad_url in (
        "https://example.com",
        "http://127.0.0.1:8000/api",
        "http://127.0.0.1:8000;x=1",
        "http://127.0.0.1:8000?next=evil",
        "http://127.0.0.1:8000#frag",
        "http://127.0.0.1\\@evil.example",
        "http://127.0.0.1:8000\r\nX-Injected: 1",
        "http://user:pass@127.0.0.1:8000",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:0",
        "http://127.0.0.1: 8000",
        "ftp://127.0.0.1:8000",
    ):
        with pytest.raises(ValueError):
            ds.validate_loopback_base_url(bad_url)

    # build_multipart_form rejects CR/LF/NUL/quotes and handles boundary collisions.
    for kwargs in (
        {"fields": {"bad\r\n": "x"}, "file_field": "file", "filename": "a.wav", "content_type": "audio/wav"},
        {"fields": {"ok": "x"}, "file_field": 'fi"le', "filename": "a.wav", "content_type": "audio/wav"},
        {"fields": {"ok": "x"}, "file_field": "file", "filename": "a\x00.wav", "content_type": "audio/wav"},
        {"fields": {"ok": "x"}, "file_field": "file", "filename": "a.wav", "content_type": "audio/wav\nEvil"},
    ):
        with pytest.raises(ValueError):
            ds.build_multipart_form(data=b"RIFF", **kwargs)

    seq = iter(["aaaa" * 6, "bbbb" * 6])
    monkeypatch.setattr(ds.secrets, "token_hex", lambda _n: next(seq))
    body, ctype = ds.build_multipart_form(
        fields={"title": "ok"},
        file_field="file",
        filename="a.wav",
        content_type="audio/wav",
        data=b"prefix----oms-demo-" + (b"aaaa" * 6) + b"suffix",
    )
    assert f"boundary=----oms-demo-{'bbbb' * 6}" in ctype
    assert (b"--" + b"----oms-demo-" + (b"bbbb" * 6)) in body

    # _request_json response cap & NaN rejection.
    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self, n: int = -1) -> bytes:
            return self._payload if n < 0 else self._payload[:n]

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    monkeypatch.setattr(
        client._opener,
        "open",
        lambda *_a, **_k: _FakeResp(b"x" * (ds._MAX_RESPONSE_BYTES + 1)),
    )
    with pytest.raises(ValueError):
        client._request_json("GET", "/api/workspaces")

    monkeypatch.setattr(client._opener, "open", lambda *_a, **_k: _FakeResp(b'{"x": NaN}'))
    with pytest.raises(ValueError):
        client._request_json("GET", "/api/workspaces")

    # login() rejects non-dict and invalid CSRF token.
    monkeypatch.setattr(client, "_request_json", lambda *_a, **_k: ["not-a-dict"])
    with pytest.raises(ValueError):
        client.login("a@example.com", "pw")

    for bad_csrf in ("", "line1\r\nline2", "tok\x00en", None, 123):
        monkeypatch.setattr(client, "_request_json", lambda *_a, _c=bad_csrf, **_k: {"csrf_token": _c, "mfa_verified": True})
        with pytest.raises(ValueError):
            client.login("a@example.com", "pw")

    # get_default_workspace_id() rejects non-dict list entries.
    monkeypatch.setattr(client, "_request_json", lambda *_a, **_k: ["bad-entry"])
    with pytest.raises(RuntimeError):
        client.get_default_workspace_id()

    # main() returns exit code 2 on invalid duration_sec.
    assert ds.main(["--duration-sec", "0"]) == 2


def test_sanitize_webvtt_idempotency_and_smuggling_guards() -> None:
    from oms.routers.tutorials import _VTT_TIMING_LINE_RE, _sanitize_webvtt_bytes

    tricky_vtt = (
        "WEBVTT\n"
        "\n"
        "<b></b>NOTE\n"
        "00:00:00.000 --> 00:00:01.000\n"
        "Dropped tag-prefixed NOTE id\n"
        "\n"
        "<b></b>STYLE\n"
        "00:00:01.000 --> 00:00:02.000\n"
        "Dropped tag-prefixed STYLE id\n"
        "\n"
        "<b></b>REGION\n"
        "00:00:02.000 --> 00:00:03.000\n"
        "Dropped tag-prefixed REGION id\n"
        "\n"
        "00:00:03.000 --> 00:00:04.000\n"
        "<b></b>\n"
        "\n"
        "00:00:04.000 --> 00:00:06.000\n"
        "<b></b>\n"
        "NOTE\n"
        "Injected note stays inside cue text\n"
        "\n"
        "00:00:06.000 --> 00:00:08.000\n"
        "<b></b>\n"
        "00:00:02.000 --> 00:00:04.000 region:evil\n"
        "Kept caption line\n"
        "bad --> arrow\n"
        "split -<b>-</b>> arrow\n"
    ).encode("utf-8")

    out = _sanitize_webvtt_bytes(tricky_vtt)
    assert out is not None
    # Strict idempotency
    assert _sanitize_webvtt_bytes(out) == out

    text = out.decode("utf-8")
    assert "Dropped tag-prefixed NOTE id" not in text
    assert "Dropped tag-prefixed STYLE id" not in text
    assert "Dropped tag-prefixed REGION id" not in text
    assert "00:00:03.000 --> 00:00:04.000" not in text  # orphan timing-only cue dropped
    assert "region:evil" not in text
    assert "bad --> arrow" not in text
    assert "split" not in text
    assert "Kept caption line" in text

    # Exactly header + 2 surviving cue blocks (zero smuggled \n\n splits)
    blocks = text.strip("\n").split("\n\n")
    assert len(blocks) == 3
    assert blocks[0] == "WEBVTT"
    assert blocks[1] == "00:00:04.000 --> 00:00:06.000\nNOTE\nInjected note stays inside cue text"
    assert blocks[2] == "00:00:06.000 --> 00:00:08.000\nKept caption line"

    # Zero empty lines inside any emitted block, and zero "-->" on any non-timing line
    for block in blocks[1:]:
        lines = block.split("\n")
        assert all(line != "" for line in lines)
        timing_lines = [line for line in lines if _VTT_TIMING_LINE_RE.fullmatch(line)]
        assert len(timing_lines) == 1
        for line in lines:
            if line != timing_lines[0]:
                assert "-->" not in line

