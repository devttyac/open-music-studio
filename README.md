<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-mark-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo-mark-light.svg">
  <img src="docs/assets/logo-mark-light.svg" alt="Open Music Studio brand mark" width="64">
</picture>

# Open Music Studio

Self-hosted AI music studio pairing a private multi-user control plane with an on-demand GPU worker for creation, editing, and stem mixing.

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg?style=flat-square)](LICENSE)
[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/open-music-studio/ci.yml?branch=main&style=flat-square&label=CI)](.github/workflows/ci.yml)
[![Open in Colab](https://img.shields.io/badge/Open%20in-Colab-orange.svg?style=flat-square&logo=googlecolab&logoColor=white)](https://colab.research.google.com/github/devttyac/open-music-studio/blob/main/worker/colab_worker.ipynb)

[Quick Start](#quick-start) · [Architecture](#architecture) · [Roadmap](#roadmap) · [Security](SECURITY.md)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/studio-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/studio-light.png">
  <img alt="Open Music Studio workbench showing the navigation rail, live GPU status capsule, waveform section editor, and playback bar" src="docs/assets/studio-light.png" width="100%">
</picture>

</div>

## Why Open Music Studio?

Creators who want prompt-to-song generation, section editing, and multitrack mixing usually trade ownership for recurring SaaS subscriptions, cloud media lock-in, and mandatory external LLM API keys. Open Music Studio replaces that model with local-disk audio ownership, a bundled song planner requiring zero third-party LLM keys, and disposable GPU compute you shut down the moment a session finishes.

## Highlights

<table>
  <tr>
    <td width="50%"><strong>Create &amp; Edit</strong><br>Compose in Simple or Custom mode with ACE-Step 1.5, plus covers, extend, and Replace Section A/B auditioning.</td>
    <td width="50%"><strong>4-Stem Web Audio Mixer</strong><br>Split tracks via Demucs htdemucs into 4 stems with mute, solo, volume sliders, and WAV or ZIP export.</td>
  </tr>
  <tr>
    <td width="50%"><strong>Zero Runaway GPU Bills</strong><br>Idle auto-shutdown, hard Compute Unit and wall-clock caps, and transient retry recovery protect Colab runtimes.</td>
    <td width="50%"><strong>Private Multi-User Security</strong><br>Scoped Tailscale sidecar isolation, mandatory TOTP MFA, and a tamper-evident audit chain protect studio users.</td>
  </tr>
</table>

> [!IMPORTANT]
> **Trust Boundary:** The Studio web interface and user APIs remain strictly private over your scoped Tailscale network. The public HTTPS listener exposes only `/api/worker/*` for bearer-authenticated outbound GPU worker traffic; all other public paths return HTTP `404`.

## Quick Start

Deploy the always-on control plane on a Linux VPS with Docker Compose v2, TLS certificates, and encrypted disk storage for `./data` and `./storage`.

1. **Configure environment secrets and TLS certificates:**

   ```bash
   cp .env.example .env && chmod 600 .env
   ```

   Populate `SESSION_SECRET`, `MFA_ENCRYPTION_KEY`, `WORKER_BEARER_TOKEN`, `METRICS_BEARER_TOKEN`, `BOOTSTRAP_ADMIN_EMAIL`, `PUBLIC_WORKER_DOMAIN`, `TS_AUTHKEY`, and `TRUSTED_PROXIES` in `.env`, then place `fullchain.pem` and `privkey.pem` inside `./infra/nginx/certs/`.

2. **Start the control plane and bind Tailscale Serve:**

   ```bash
   docker compose --profile tailscale up -d --build
   docker compose exec tailscale tailscale serve --bg http://nginx:8080
   ```

   For direct **Dockge** installs without building from source, pull the prebuilt multi-arch image (`ghcr.io/devttyac/open-music-studio:latest`) following [docs/wiki/ops-deployment.md](docs/wiki/ops-deployment.md).

3. **Run database migrations and bootstrap the admin account:**

   ```bash
   docker compose exec app alembic -c /app/backend/alembic.ini upgrade head
   docker compose exec app python -m oms.cli bootstrap-admin
   ```

**Expected result:** Open your private Tailscale HTTPS URL, sign in with the bootstrapped administrator credentials, and complete mandatory TOTP MFA enrollment. Confirm both `/healthz` and `/readyz` return healthy status responses from inside the private network.

**Running the GPU Worker:** Open [worker/colab_worker.ipynb](worker/colab_worker.ipynb) in Google Colab (L4 or A100), set `OMS_WORKER_URL` and `OMS_WORKER_TOKEN` via Colab Secrets, and run Cells 1–4 until the top-bar status pill turns online. To run on your own NVIDIA CUDA GPU (12–16 GB VRAM minimum recommended) instead of Colab, follow the local worker instructions in [docs/wiki/ops-deployment.md](docs/wiki/ops-deployment.md).

## Architecture

```mermaid
flowchart LR
  accDescr: Private tailnet users reach the Studio through a scoped Tailscale sidecar and dual-listener Nginx proxy. The FastAPI control plane persists audio and SQLite or PostgreSQL metadata on local disk while stateless Colab or local CUDA GPU workers connect outbound over HTTPS.
  Users["Private Tailnet Studio Users"] --> TS["Scoped Tailscale Sidecar"]
  TS --> Nginx["Dual-Listener Nginx"]
  Nginx -->|"Private listener"| API["FastAPI Control Plane"]
  API --> Store["Local Disk + SQLite / PG"]
  Worker["GPU Worker (Colab / CUDA)"] -->|"Outbound HTTPS /api/worker/*"| Nginx
  Nginx -->|"Public TLS listener only"| API
```

The FastAPI backend enforces fair round-robin job claiming, automatic lease recovery for dropped workers, StruQ delimiter framing around prompts passed to the built-in Qwen 5Hz-LM planner, and UUID-based atomic writes across `./storage`. On the worker side, ACE-Step 1.5 and Demucs unload sequentially so both engines share one GPU, with weights cached on ephemeral SSD or an isolated Drive folder. SQLite WAL runs by default with optional PostgreSQL via `DATABASE_URL`. Retention cleanup executes on demand through Admin dry-run previews and token-confirmed deletion rather than an automatic background cron loop.

<details>
<summary>Testing &amp; Verification</summary>

Run the backend, worker, and frontend suites separately before submitting a pull request. Continuous integration in [.github/workflows/ci.yml](.github/workflows/ci.yml) also runs `pip-audit`, `npm audit`, CycloneDX SBOM generation, and Trivy configuration scans.

```bash
# Backend unit, integration, and StruQ prompt-injection tests
pytest -v backend/tests

# Worker protocol, retry resilience, and StruQ tests
pytest -v worker/tests

# Frontend typecheck, unit tests, production build, and Playwright E2E
cd frontend
npx tsc --noEmit
npm test -- --run
npm run build
npm run test:e2e
```

</details>

<details>
<summary>Documentation &amp; Operations</summary>

- [User Guide](docs/wiki/user-guide.md) — Creation modes, audio seeds, section editing, 4-stem mixer, and batch queues.
- [Operations &amp; Deployment Guide](docs/wiki/ops-deployment.md) — Docker Compose, Dockge/GHCR, Tailscale Funnel fallback, local CUDA worker, backups, and user data erasure.
- [Security &amp; MFA Guide](docs/wiki/security-and-mfa.md) — TOTP enrollment, recovery codes, MFA key rotation, and audit chain verification.
- [Product Requirements (PRD)](docs/PRD.md) — Functional and non-functional requirements baseline.
- [System Design](docs/DESIGN.md) — Architecture, data model, and brand system.
- [SBOM &amp; ML-BOM](docs/SBOM-ML-BOM.md) — Pinned model revisions, container base images, CycloneDX SBOMs, and SHA-256 weight verification.
- [Testing Guide](TESTING.md) — Automated verification layers and Chromium/WebKit E2E coverage.

</details>

## Roadmap

The items below are **planned / not yet implemented** in the current release:

- **Phase 2 — Serverless `$0`-idle GPU worker:** Add Modal and RunPod Serverless worker adapters to remove persistent idle GPU spend.
- **Phase 2 — Vocal Tune:** Add real-time Web Audio pitch correction paired with offline quality rendering.
- **Phase 2 — Actions:** Add a context-aware `/` command palette, Audio-to-MIDI conversion, and clip reverse.
- **Phase 3 — Extensibility:** Add an optional external LLM prompt enhancer hook, YuE2-3B and Apple Silicon MLX adapters, and LoRA voice profiles.

## Contributing

Pull requests and bug reports are welcome. Run the backend, worker, and frontend checks under **Testing & Verification** above before submitting changes, and avoid committing `.env` files, personal IPs, hostnames, emails, or real credentials.

## Security

Review [SECURITY.md](SECURITY.md) for supported versions, scope boundaries, and private vulnerability reporting instructions. Submit synthetic test vectors only; never include live credentials, tokens, or private infrastructure details.

## License

Released under the [Apache License 2.0](LICENSE). Upstream machine learning models—including ACE-Step 1.5, the bundled Qwen 5Hz-LM planner, and Demucs—carry separate licenses; review [docs/SBOM-ML-BOM.md](docs/SBOM-ML-BOM.md) before commercial redistribution.

<!-- readme-craft:style=product-gallery palette=warm-vermilion-stone layout=centered-gallery diagram=mermaid-flowchart -->
