<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-mark-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo-mark-light.svg">
  <img src="docs/assets/logo-mark-light.svg" alt="Open Music Studio brand mark" width="64">
</picture>

# Open Music Studio

Self-hosted AI music studio giving creators local-disk audio ownership across private multi-user editing, stem mixing, and on-demand GPU workers.

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg?style=flat-square)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/open-music-studio/ci.yml?branch=main&style=flat-square&label=CI)](.github/workflows/ci.yml)
[![Open in Colab](https://img.shields.io/badge/Open%20in-Colab-orange.svg?style=flat-square&logo=googlecolab&logoColor=white)](https://colab.research.google.com/github/devttyac/open-music-studio/blob/main/worker/colab_worker.ipynb)

[Quick Start](#quick-start) · [GPU Workers](#gpu-worker-modes) · [Architecture](#architecture) · [Roadmap](#roadmap) · [Security](SECURITY.md)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/studio-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/studio-light.png">
  <img alt="Open Music Studio workbench showing the navigation rail, live GPU status capsule, waveform section editor, and playback bar" src="docs/assets/studio-light.png" width="100%">
</picture>

</div>

## Why Open Music Studio?

Cloud music generators lock finished tracks behind subscriptions and require third-party LLM keys. Open Music Studio stores audio and lineage on your own disk, plans songs locally with Qwen 5Hz-LM, and runs disposable GPU compute only while you create.

## Highlights

<table>
  <tr>
    <td width="50%"><strong>Create &amp; Edit</strong><br>Compose in Simple or Custom mode with ACE-Step 1.5, covers, extend, and Replace Section A/B auditioning.</td>
    <td width="50%"><strong>4-Stem Web Audio Mixer</strong><br>Split tracks via Demucs htdemucs into 4 stems with mute, solo, volume sliders, and WAV or ZIP export.</td>
  </tr>
  <tr>
    <td width="50%"><strong>Interchangeable GPU Backends</strong><br>Switch between Headless Colab Auto-Wake, manual notebook, local CUDA, or Modal/webhook scale-to-zero workers.</td>
    <td width="50%"><strong>Private Multi-User Control</strong><br>Scoped Tailscale access, mandatory TOTP MFA, quotas, and a hash-chained audit log protect shared studios.</td>
  </tr>
</table>

> [!IMPORTANT]
> **Trust Boundary:** The Studio UI and user APIs remain private inside your scoped Tailscale network. The public HTTPS listener forwards only bearer-authenticated `/api/worker/*` traffic; every other public path returns HTTP `404`.

## GPU Worker Modes

All four workers use the same outbound HTTPS bearer protocol without changing UI code or schemas:

| Mode | Provider | Best For | Idle / Cold Start | Guide |
| --- | --- | --- | --- | --- |
| **Headless Colab Auto-Wake** | `colab` | Colab Pro / Ultra, zero manual tabs | Auto-boots &amp; deletes (~2–4 min) | [§5a](docs/wiki/ops-deployment.md#5a-headless-google-colab-auto-wake-serverless_providercolab--recommended-for-colab-pro--ultra) |
| **Manual Colab Notebook** | `none` | Interactive L4/A100 (`colab_worker.ipynb`) | 15 min idle; 25.0 CU / 4 h caps | [§5b](docs/wiki/ops-deployment.md#5b-manual-google-colab-notebook-workercolab_workeripynb) |
| **Local NVIDIA CUDA GPU** | `none` | Linux or WSL2 (12–16 GB min, 24 GB ideal) | Always-on (`0`); local SSD cache | [§5c](docs/wiki/ops-deployment.md#5c-running-the-model-locally-without-google-colab) |
| **Modal / Custom Webhook** | `modal\|webhook` | Scale-to-zero cloud (`modal_worker.py`) | Scales to zero when idle | [§5d](docs/wiki/ops-deployment.md#5d-serverless-0-idle-gpu-worker-modal--custom-webhook) |

## Quick Start

Deploy on a Linux VPS with Docker Compose v2, TLS certs, and encrypted `./data` and `./storage` volumes.

1. **Configure secrets and TLS:**

   ```bash
   cp .env.example .env && chmod 600 .env
   ```

   Set `SESSION_SECRET`, `MFA_ENCRYPTION_KEY`, `WORKER_BEARER_TOKEN`, `METRICS_BEARER_TOKEN`, `BOOTSTRAP_ADMIN_EMAIL`, `PUBLIC_WORKER_DOMAIN`, `TS_AUTHKEY`, `TRUSTED_PROXIES`, and optional `SERVERLESS_PROVIDER`; add `fullchain.pem` and `privkey.pem` in `./infra/nginx/certs/`.

2. **Start and bind Tailscale Serve:**

   ```bash
   docker compose --profile tailscale up -d --build
   docker compose exec tailscale tailscale serve --bg http://nginx:8080
   ```

   For **Dockge / GHCR** (`linux/amd64,linux/arm64`), use `docker-compose.ghcr.yml` with immutable `OMS_IMAGE_DIGEST=<64-hex-sha256-digest>` (`@sha256:...`). Mutable tags like `:latest` are rejected.

3. **Migrate and bootstrap admin:**

   ```bash
   docker compose exec app alembic -c /app/backend/alembic.ini upgrade head
   docker compose exec app python -m oms.cli bootstrap-admin
   ```

**Expected result:** Sign in over Tailscale HTTPS, enroll TOTP MFA, verify `/healthz` and `/readyz`, and start a [GPU worker mode](#gpu-worker-modes).

## Architecture

```mermaid
flowchart LR
  accTitle: Open Music Studio control-plane and GPU worker architecture
  accDescr: Private tailnet users pass through a scoped Tailscale sidecar and dual-listener Nginx proxy into the FastAPI control plane, which persists media and SQLite or PostgreSQL state, coordinates wakes through ServerlessWakeCoordinator, and serves four interchangeable outbound-HTTPS GPU worker modes.
  Users["Private Tailnet Users"] --> TS["Tailscale Sidecar (TCP 443)"]
  TS --> Nginx["Dual-Listener Nginx (:8080 / :8443)"]
  Nginx -->|"Private :8080 (UI, API, /metrics)"| App["FastAPI Control Plane (UID 1000)"]
  App --> Store["./storage + SQLite WAL / PostgreSQL"]
  App --> Wake["ServerlessWakeCoordinator"]
  Wake -.->|"Colab API v1beta"| W1["Headless Colab Auto-Wake"]
  Wake -.->|"HMAC-SHA256 Webhook"| W4["Modal / Custom Webhook"]
  W1 -->|"HTTPS /api/worker/*"| Nginx
  W2["Manual Colab Notebook"] -->|"HTTPS /api/worker/*"| Nginx
  W3["Local CUDA GPU"] -->|"HTTPS /api/worker/*"| Nginx
  W4 -->|"HTTPS /api/worker/*"| Nginx
  Nginx -->|"Public :8443 only"| App
```

The FastAPI container runs read-only as UID `1000`, bundles `/app/worker/`, and schedules jobs fairly with lease recovery and StruQ prompt framing. Retention cleanup requires a dry-run preview and one-time confirmation token.

<details>
<summary>Worker Configuration &amp; Safeguards</summary>

- **Headless Colab (`backend/oms/colab_adapter.py`):** `colaboratory.googleapis.com/v1beta`, deterministic `COLAB_RUNTIME_ID` (default `oms-worker`), strict HTTPS proxy allowlist (`.prod.googleusercontent.com`, `.prod.r.colab.dev`, `.colab.research.google.com`, `.colab.google.com`), DNS pinning, no-redirect WSS, `/app/worker/` uploads, `0600` ephemeral env unlinked on boot, separate `drive.readonly` token + `COLAB_EXPECTED_MANIFEST_SHA256`, graceful drain, and `?force=true` hard-stop (`DELETE /v1beta/runtimes/{id}`).
- **Manual Colab (`worker/colab_worker.ipynb`):** Colab Secrets, `15 min` idle, `25.0 CU` / `4 h` caps, `runtime.unassign()`.
- **Local CUDA (`worker/oms_worker.py --engine gpu`):** Hash-locked `requirements-gpu.txt` (Py 3.12) / `requirements-gpu-py313.txt` (Py 3.13), `OMS_LOCAL_CACHE_DIR`, auto-shutdown `0`.
- **Modal / Webhook (`backend/oms/serverless.py`, `worker/modal_worker.py`):** HMAC-SHA256 + nonce contract, isolated `oms-wake-secrets` vs `oms-worker-secrets`, read-only Volumes.
- **L5 GPU status:** L1–L4 suites cover protocol contracts; `TESTING.md` L5 Colab smoke items remain unchecked until post-deploy track generation.

</details>

<details>
<summary>Testing &amp; Verification</summary>

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs `pip-audit`, `npm audit`, CycloneDX SBOM, and Trivy scans.

```bash
pytest -v backend/tests
pytest -v worker/tests
cd frontend && npx tsc --noEmit && npm test -- --run && npm run build && npm run test:e2e
```

</details>

## Documentation

- [User Guide](docs/wiki/user-guide.md) · [Operations &amp; Deployment (§5a–§5d)](docs/wiki/ops-deployment.md) · [Security &amp; MFA](docs/wiki/security-and-mfa.md)
- [PRD](docs/PRD.md) · [System Design](docs/DESIGN.md) · [SBOM &amp; ML-BOM](docs/SBOM-ML-BOM.md) · [Testing Guide](TESTING.md)

## Roadmap

**Shipped:** Headless Colab Auto-Wake (`SERVERLESS_PROVIDER=colab`) and Modal/webhook serverless adapters (`SERVERLESS_PROVIDER=modal|webhook`).

**Planned:**

- **Phase 2:** Dedicated RunPod-native adapter, Vocal Tune, `/` command palette, Audio-to-MIDI, and clip reverse.
- **Phase 3:** Optional external LLM prompt enhancer, YuE2-3B and Apple Silicon MLX adapters, and LoRA voice profiles.

## Contributing

Open a pull request after running the checks under **Testing &amp; Verification**. Exclude `.env` files, real credentials, emails, and private IPs.

## Security &amp; License

Report vulnerabilities privately via [SECURITY.md](SECURITY.md) using synthetic vectors only. Licensed under [Apache License 2.0](LICENSE); upstream ML models (ACE-Step 1.5, Qwen 5Hz-LM, Demucs `htdemucs`) carry separate licenses — see [docs/SBOM-ML-BOM.md](docs/SBOM-ML-BOM.md).

<!-- readme-craft:style=product-gallery palette=warm-vermilion-stone layout=centered-gallery diagram=mermaid-flowchart -->
