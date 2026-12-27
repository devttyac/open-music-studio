# Open Music Studio — Software & Machine Learning Bill of Materials (SBOM / ML-BOM)

**Document Version:** 1.0
**Scope:** Control Plane (`backend/`, `frontend/`), Container Infrastructure (`Dockerfile`, `docker-compose.yml`, `infra/`), and Stateless GPU Worker (`worker/`)

---

## 1. Machine Learning & AI Component Inventory (ML-BOM)

| Component | Upstream Source / Artifact | Version / Immutable Pin | Purpose in Open Music Studio | Upstream License (Verify Before Commercial Use) | Deserialization & Integrity Control |
|---|---|---|---|---|---|
| **ACE-Step 1.5 (DiT Audio Generator)** | `https://github.com/ACE-Music/ACE-Step-1.5` (`acestep-v15-turbo`) | Commit SHA `2e59c9d00d62c86ddb3d3b779203a20663f001f7` (enforced via `^[0-9a-f]{40}$` check in `worker/colab_worker.ipynb`) | `text2music`, audio-conditioned `cover`, section `repaint`, and `extend` synthesis | Apache-2.0 (verify upstream repo `LICENSE` & model card on Hugging Face) | Prefer `.safetensors` weights; `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1`; optional `OMS_MODEL_SHA256_MANIFEST` verification |
| **ACE-Step Built-in 5Hz-LM Planner** | Bundled Qwen-based 5Hz-LM checkpoint (`acestep-5Hz-lm-1.7B`) loaded by `LLMHandler` | Loaded with pinned ACE-Step 1.5 commit `2e59c9d00d62c86ddb3d3b779203a20663f001f7` | Converts Simple-mode song concepts into structured lyrics/musical plans (no external LLM API keys) | Upstream Qwen / ACE-Step model card license (verify before commercial use) | StruQ XML delimiter framing (`payload["struq"]["xml_envelope"]`) + `DATA_ONLY_LM_FRAMING`; unframed flat prompt keys rejected fail-closed |
| **Demucs (`htdemucs`)** | PyPI `demucs` (`https://github.com/facebookresearch/demucs`) | `demucs==4.0.1` | 4-stem source separation (`vocals`, `drums`, `bass`, `other`) | MIT License | `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1`; sequential VRAM teardown between ACE-Step and Demucs |

---

## 2. Container Base Image Inventory

| Service / Stage | Base Image | Pinned Patch Tag | Runtime Privilege Posture |
|---|---|---|---|
| Frontend Build Stage (`Dockerfile`) | `node` | `node:22.14.0-alpine3.21` | Build-time only; discarded before runtime image |
| Backend Runtime (`Dockerfile`) | `python` | `python:3.12.9-slim-bookworm` + Debian `ffmpeg` | Non-root `oms` (`UID 1000`), `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges` |
| Split Reverse Proxy (`docker-compose.yml`) | `nginxinc/nginx-unprivileged` | `nginxinc/nginx-unprivileged:1.27.4-alpine` | Non-root UID `101`, listens on `:8443` & `:8080`, `read_only: true`, `cap_drop: [ALL]` |
| Private Access Sidecar (`docker-compose.yml`) | `tailscale/tailscale` | `tailscale/tailscale:v1.82.0` | Userspace networking (`TS_USERSPACE=true`), `cap_drop: [ALL]`, zero `CAP_SYS_MODULE` |
| Optional PostgreSQL (`docker-compose.yml`, commented) | `postgres` | `postgres:16.8-alpine3.21` | Optional operator profile (`--profile postgres`) |

> **Release Digest Pinning:** Before publishing tagged container releases, resolve each pinned base image to its immutable `@sha256:<digest>` using `docker buildx imagetools inspect <image>:<tag>` and lock the digest in `Dockerfile` and `docker-compose.yml`.

---

## 3. Core Software Dependencies Summary

- **Backend (`backend/pyproject.toml`):** FastAPI, Uvicorn, SQLAlchemy 2.0 (async), Alembic, `aiosqlite` (and optional `asyncpg`), Pydantic v2, `argon2-cffi`, `pyotp`, `cryptography`, `python-multipart`, `prometheus-client`, `httpx`, `websockets`, and `numpy==2.5.5` (exact-pinned CPU DSP runtime dependency for Vocal Tune with prebuilt `manylinux` wheels for `x86_64`/`aarch64` on Python 3.12+). All direct runtime dependencies are exact-pinned (`==`).
- **Worker (`worker/pyproject.toml`):** `httpx==0.28.1`, `pydantic==2.11.3`, `pytest==8.3.5` (`[dev]`), `demucs==4.0.1` (`[gpu]`), plus commit-pinned ACE-Step 1.5 inside Colab.
- **Frontend (`frontend/package.json` + `package-lock.json`):** React, TypeScript, Vite, Vitest, Testing Library, Playwright (dev/E2E). Installed deterministically via `npm ci`.

---

## 4. Generating CycloneDX SBOMs & Verifying Model Weight Digests

### Automated CycloneDX SBOM Generation
The GitHub Actions workflow (`.github/workflows/ci.yml`) generates CycloneDX JSON SBOMs on every push and pull request and uploads them as `cyclonedx-sbom` workflow artifacts. Operators can also generate them locally:

```bash
# Python environment CycloneDX SBOM (backend + worker)
pip install cyclonedx-bom
cyclonedx-py environment --of JSON -o sbom/python-sbom.cdx.json

# Frontend npm CycloneDX SBOM
cd frontend && npx --yes @cyclonedx/cyclonedx-npm --output-file ../sbom/frontend-sbom.cdx.json
```

### Model Weight SHA-256 Verification Procedure (`OMS_MODEL_SHA256_MANIFEST`)
All worker modes (**Headless Colab Auto-Wake**, **Manual Colab**, **Local CUDA GPU**, and **Modal**) enforce fail-closed SHA-256 manifest verification when loading cached weights:
1. After completing the first verified weight download (e.g., `L5-COLAB-01`, local SSD cache, or `modal run worker/modal_worker.py::bootstrap_weights`), compute SHA-256 digests for every non-`.lock` weight, tokenizer, and config file inside your cache directory:
   ```bash
   python3 -c '
   import hashlib, json
   from pathlib import Path
   root = Path("/path/to/oms-model-cache")
   manifest = {}
   for p in sorted(root.rglob("*")):
       if p.is_file() and not p.name.endswith(".lock"):
           h = hashlib.sha256()
           with p.open("rb") as fh:
               for chunk in iter(lambda: fh.read(1048576), b""):
                   h.update(chunk)
           manifest[str(p.relative_to(root))] = h.hexdigest()
   print(json.dumps(manifest, indent=2))
   ' > /path/outside-cache/model-manifest.json
   ```
2. **Where to place `model-manifest.json` (must live outside `cache_root`):**
   - **Headless Colab Auto-Wake (`COLAB_WEIGHTS_DRIVE_FILE_ID`):** Include `model-manifest.json` at the root of the tar archive AND pin its 64-hex SHA-256 in `COLAB_EXPECTED_MANIFEST_SHA256` on the VPS (with a separate `drive.readonly`-only `COLAB_DRIVE_OAUTH_REFRESH_TOKEN`); `oms_bootstrap.py` verifies that pin before moving it to `/tmp/oms-manifest/model-manifest.json`.
   - **Manual Colab:** Save to `/content/drive/MyDrive/oms_model_cache_isolated/model-manifest.json` and set `OMS_MODEL_SHA256_MANIFEST` to that path (outside `/content/oms-model-cache`).
   - **Local CUDA GPU:** Keep outside `OMS_LOCAL_CACHE_DIR` and pass via `OMS_MODEL_SHA256_MANIFEST`.
   - **Modal:** `bootstrap_weights` stores it automatically in the separate read-only `oms-model-manifest` Volume and prints `OMS_EXPECTED_MANIFEST_SHA256`.
3. Every worker fails closed if any file is missing, is a symlink, is unlisted in the manifest, or fails SHA-256 verification.
