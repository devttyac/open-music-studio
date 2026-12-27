# Open Music Studio — Operations & Deployment Guide

This guide covers self-hosting the Open Music Studio control plane on a Linux VPS with Docker Compose, isolating studio users via a scoped userspace Tailscale sidecar, exposing `/api/worker/*` safely over public HTTPS, encrypting stored media at rest, and operating all supported GPU worker modes (Headless Colab Auto-Wake, Manual Colab Notebook, Local CUDA GPU, and Modal / Custom Webhook).

---

## 1. Architecture Overview

Open Music Studio separates **always-on control & storage** from **on-demand GPU compute**:

- **VPS Control Plane (`docker-compose.yml`):**
  - `app`: FastAPI web/API backend (`python:3.12.9-slim-bookworm`, non-root `oms` UID `1000`, `read_only: true`, `cap_drop: [ALL]`), SQLite WAL database (or optional PostgreSQL via `DATABASE_URL`), persistent local-disk media storage (`STORAGE_ROOT`), `ffmpeg` normalization pipeline, lease reaper, housekeeping scheduler, and the provider-agnostic `ServerlessWakeCoordinator`. The image bundles `worker/oms_worker.py` and the hash-locked GPU requirement files under `/app/worker/` so Headless Colab Auto-Wake can upload the exact pinned worker version directly.
  - `nginx`: Unprivileged dual-listener reverse proxy (`nginxinc/nginx-unprivileged:1.27.4-alpine`, `cap_drop: [ALL]`, `read_only: true`, strictly on `oms_internal`). Public HTTPS (`443 -> 8443`, `PUBLIC_WORKER_DOMAIN`) allows **only** `/api/worker/*` (`client_max_body_size 160M`, strict `$remote_addr` anti-spoofing) and returns HTTP `404` for every other path. The private Tailscale listener (`:8080`) serves the full Studio UI, `/api/*`, Admin, and authenticated/loopback `/metrics`, forwarding `X-Forwarded-Proto: https` and per-user Tailscale client IPs (`$tailscale_client_ip`, extracted strictly from the rightmost valid IPv4/IPv6 hop set by Tailscale Serve).
  - `nginx-external` *(optional, `--profile tailscale-external`)*: Dedicated unprivileged guest reverse proxy (`infra/nginx/nginx-external.conf`, `cap_drop: [ALL]`, `read_only: true`, zero host ports, zero TLS private keys mounted) listening **only** on `:8081`. Bridges `oms_external_edge` to `app:8000` over `oms_internal` while hard-blocking `/api/admin/*`, `/api/worker/*`, `/api/worker-control/*`, `/api/stats/global`, `/api/stats/admin`, `/metrics`, `/readyz`, `/api/docs`, `/openapi.json`, and `/redoc` with HTTP `404`.
  - `tailscale`: Scoped userspace sidecar (`tailscale/tailscale:v1.82.0`, `TS_USERSPACE=true`, `read_only: true`, `cap_drop: [ALL]`, zero `CAP_SYS_MODULE`) tagged `tag:open-music-studio` on `oms_internal` with declarative read-only `TS_SERVE_CONFIG=/config/serve-private.json` (`http://nginx:8080`, `AllowFunnel: false`) so container recreates and Dockge updates preserve Serve routing automatically.
  - `tailscale-external` *(optional, `--profile tailscale-external`)*: Dedicated userspace sidecar (`read_only: true`, `cap_drop: [ALL]`) tagged `tag:oms-external` for **Tailscale Node Sharing**. Isolated solely on `oms_external_edge` with zero network path to `app:8000`, `nginx:8080`, `nginx:8443`, or `postgres`, and declaratively locked via `TS_SERVE_CONFIG=/config/serve-external.json` (`http://nginx-external:8081`, `AllowFunnel: false`) so external guests connect from their own Tailscale accounts and never join the operator's personal tailnet.
- **Stateless GPU Worker (4 interchangeable modes — all speak the exact same outbound HTTPS `/api/worker/*` protocol):**
  1. **Headless Google Colab Auto-Wake (`SERVERLESS_PROVIDER=colab`, Section 5a):** Recommended for Google Colab Pro / Pro+ / Ultra subscribers. When a job is queued, the VPS calls the official Colab API (`colaboratory.googleapis.com/v1beta`) to boot a GPU runtime, uploads `oms_worker.py` over the Jupyter Contents API, launches it via WSS with a `0600` ephemeral env file, and deletes the runtime on idle or admin hard-stop (`?force=true`).
  2. **Manual Google Colab Notebook (`SERVERLESS_PROVIDER=none`, Section 5b):** Open `worker/colab_worker.ipynb` in a browser and run Cells 1–4 manually using Colab Secrets.
  3. **Local NVIDIA CUDA GPU (`SERVERLESS_PROVIDER=none`, Section 5c):** Run `worker/oms_worker.py --engine gpu` on your own Linux or Windows/WSL2 machine with persistent local SSD model cache (no Google Drive needed).
  4. **Serverless Modal / Custom Webhook (`SERVERLESS_PROVIDER=modal|webhook`, Section 5d):** Signed HTTPS webhook wakes a 0-idle cloud GPU container (`worker/modal_worker.py` or compatible endpoint).

---

## 2. VPS Prerequisites, Disk Encryption & First-Time Deployment

### Prerequisites & Disk Encryption at Rest
- Linux VPS with Docker Engine (`>= 24`) and Docker Compose v2 (`docker compose`).
- **Full-Disk Encryption (LUKS / dm-crypt) Required:** Provision `./data` (SQLite/PostgreSQL database) and `./storage` (user voice recordings, audio seeds, master tracks, stems) on a **LUKS-encrypted volume** (or cloud provider KMS-encrypted block volume) so stored audio and TOTP metadata remain protected at rest.
- A domain or subdomain (`PUBLIC_WORKER_DOMAIN`, e.g., `worker.example.com`) pointing to your VPS public IP for TLS certificates placed at `./infra/nginx/certs/fullchain.pem` and `./infra/nginx/certs/privkey.pem`.
- A Tailscale tailnet with ACL tag `tag:open-music-studio` configured (see Section 3).
- Sufficient local disk space for audio storage (`>= 20 GB` recommended for active studios).

### Configuration & Bootstrap Steps
1. Clone the repository and create your environment file from the template:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
2. Generate strong random secrets for `SESSION_SECRET`, `MFA_ENCRYPTION_KEY`, `WORKER_BEARER_TOKEN`, and `METRICS_BEARER_TOKEN`:
   ```bash
   python3 -c "import secrets; print('SESSION_SECRET=' + secrets.token_hex(32))"
   python3 -c "import secrets; print('MFA_ENCRYPTION_KEY=' + secrets.token_hex(32))"
   python3 -c "import secrets; print('WORKER_BEARER_TOKEN=' + secrets.token_urlsafe(48))"
   python3 -c "import secrets; print('METRICS_BEARER_TOKEN=' + secrets.token_urlsafe(32))"
   ```
3. Set `BOOTSTRAP_ADMIN_EMAIL`, `PUBLIC_WORKER_DOMAIN`, `TS_AUTHKEY`, `TRUSTED_PROXIES`, and desired default quotas/retention intervals in `.env`.
4. Launch the production stack (with scoped private Tailscale sidecar; add `--profile tailscale-external` if enabling isolated external Node Sharing — see Section 3b):
   ```bash
   docker compose --profile tailscale up -d --build
   ```
   *(For local development with loopback-only host bindings on `127.0.0.1:8000` and `127.0.0.1:8080`, run `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`.)*
5. Verify declarative Tailscale Serve routing (automatically applied on startup via `TS_SERVE_CONFIG=/config/serve-private.json` -> `http://nginx:8080`, and preserved across Dockge updates with `AllowFunnel: false`):
   ```bash
   docker compose exec tailscale tailscale serve status
   ```
   *(If running behind an existing Nginx Proxy Manager on a shared Docker network, point `upstream oms_app` in your VPS-local `nginx.conf` to an unambiguous container name such as `open-music-studio-app:8000` instead of `app:8000` to avoid Docker DNS collisions. If public inbound TCP `443` is blocked by your VPS firewall, bind `127.0.0.1:18443:8443` on `nginx` and expose only `/api/worker/*` via `sudo tailscale funnel --bg --https=8443 https+insecure://127.0.0.1:18443`.)*
6. Run initial database migrations before creating users:
   ```bash
   docker compose exec app alembic -c /app/backend/alembic.ini upgrade head
   ```
7. Provision the initial administrator account interactively via CLI (passwords are never printed to container startup logs or stored in `.env`):
   ```bash
   docker compose exec app python -m oms.cli bootstrap-admin
   ```
   Log in over your Tailscale HTTPS URL and complete mandatory TOTP MFA enrollment immediately.

### Dockge Direct Install (Prebuilt GHCR Image)
Instead of cloning the repository and building locally, you can deploy the prebuilt multi-arch image (`linux/amd64`, `linux/arm64`) published to GitHub Container Registry by `.github/workflows/publish-image.yml` using the `docker-compose.ghcr.yml` overlay:

1. Create a stack directory (e.g., `/opt/stacks/open-music-studio`) with:
   - `docker-compose.yml` and `docker-compose.ghcr.yml` (set `OMS_IMAGE_DIGEST=<64-hex-sha256-digest>` in `.env` — copy the digest from the GHCR package page or the `publish-image.yml` workflow output after the first release tag publish; mutable tags are rejected by `docker-compose.ghcr.yml`)
   - `./infra/nginx/nginx.conf` (and `./infra/nginx/nginx-external.conf` if using `--profile tailscale-external`) plus TLS certs in `./infra/nginx/certs/` (matching the volume paths in `docker-compose.yml`)
   - `./infra/tailscale/` (`serve-private.json` and, if using `--profile tailscale-external`, `serve-external.json`) mounted read-only at `/config:ro` so Dockge image updates retain Tailscale Serve routing automatically
   - `.env` (`chmod 600 .env`) populated from `.env.example` with generated secrets and `OMS_IMAGE_DIGEST`
   - Pre-created writable directories owned by UID `1000:1000` (since `app` runs as non-root `oms` with `read_only: true`):
     ```bash
     mkdir -p data storage && chown -R 1000:1000 data storage
     ```
   - Ensure the `ghcr.io/devttyac/open-music-studio` package is set to **public** (or authenticate Dockge's Docker host to `ghcr.io` with a read-packages token).
2. In **Dockge**, deploy using both files (`docker compose -f docker-compose.yml -f docker-compose.ghcr.yml up -d`) or merge the `image: ghcr.io/devttyac/open-music-studio@sha256:<64-hex-digest>` line into `compose.yaml`.
3. Run migrations and bootstrap your admin account:
   ```bash
   docker compose exec app alembic -c /app/backend/alembic.ini upgrade head
   docker compose exec app python -m oms.cli bootstrap-admin
   ```

---

## 3. Scoped Tailscale Sidecar Isolation

Never grant invited studio users broad access to your VPS host or personal tailnet. Open Music Studio supports two complementary Tailscale sidecar patterns:

### 3a. Private Tailnet Sidecar (`--profile tailscale`, `tag:open-music-studio`)
For your own devices and trusted members inside your tailnet, configure your Tailscale ACL policy using `infra/tailscale/acl-template.json`:

1. Define `tagOwners` for `tag:open-music-studio` (owned strictly by `autogroup:admin`).
2. Create an ephemeral auth key scoped to `tag:open-music-studio` and set `TS_AUTHKEY` in `.env`.
3. Add an explicit grant allowing `group:open-music-users` **TCP port `443` ONLY** to `tag:open-music-studio`:
   - Plaintext TCP `80` is denied.
   - SSH (`port 22`), direct app port (`8000`), Syncthing (`8384`), LAN subnet routers, and other tailnet machines are denied.
4. `tailscale` mounts `./infra/tailscale:/config:ro` and sets `TS_SERVE_CONFIG=/config/serve-private.json` (with `read_only: true` and `AllowFunnel: false`), binding HTTPS `:443` to `http://nginx:8080` automatically on every restart or Dockge update.

### 3b. Isolated External-User Sidecar via Tailscale Node Sharing (`--profile tailscale-external`, `tag:oms-external`)
When inviting friends or external collaborators who should **never** join your personal tailnet or see your VPS, Macs, Syncthing, or LAN devices, use the dedicated opt-in `tailscale-external` sidecar with **Tailscale Node Sharing**:

- **Why Node Sharing + a dedicated sidecar:** External guests remain on their own personal Tailscale accounts and see **only** the single shared `open-music-studio-guest` node on TCP `443`.
- **Three layers of isolation:**
  1. **Tailscale ACL (`infra/tailscale/acl-external-sharing.json`):** Declares `tag:oms-external` (owned by `autogroup:admin`), grants `autogroup:shared` **TCP `443` ONLY** to `tag:oms-external`, grants zero outbound paths from `tag:oms-external` (blocking lateral movement to `tag:open-music-studio` or LAN CIDRs), and ships built-in ACL `tests` that reject policy drift.
  2. **Docker network isolation (`oms_external_edge`):** `tailscale-external` attaches **only** to `oms_external_edge` alongside the dedicated `nginx-external` container — it has zero L3/DNS route to `app:8000`, `nginx:8080`, `nginx:8443`, `tailscale`, or `postgres`, and `nginx-external` mounts zero TLS private keys. Both sidecars run `TS_USERSPACE=true`, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, writable `/tmp`, `/run`, and `/var/cache` `tmpfs` mounts, and declarative read-only `TS_SERVE_CONFIG` (`serve-external.json` -> `http://nginx-external:8081`, `AllowFunnel: false`).
  3. **Dedicated Nginx guest listener (`nginx-external:8081`):** Hard-blocks `/api/admin/*`, `/api/worker/*`, `/api/worker-control/*`, `/api/stats/global`, `/api/stats/admin`, `/metrics`, `/readyz`, `/api/docs`, `/openapi.json`, and `/redoc` (exact paths, subpaths, and case variants) with HTTP `404`, while serving standard guest Studio routes, SSE (`/api/events`), and per-user rate-limited login/MFA (`/api/auth/login`, `/api/auth/mfa/*`). Both `nginx:8080` and `nginx-external:8081` forward `X-Forwarded-Proto: https` and overwrite both `X-Real-IP` and `X-Forwarded-For` with the verified rightmost IPv4/IPv6 Tailscale Serve hop (`$tailscale_client_ip`), stripping any client-spoofed prefix without weakening `:8443` public anti-spoofing.

#### Activation Steps
1. Merge `infra/tailscale/acl-external-sharing.json` into **Tailscale Admin Console → Access Controls** and confirm all built-in `tests` pass. *(Note: Tailscale rejects `"src": "autogroup:shared"` inside `"tests"`, so once an external guest accepts a share invite you may optionally add a concrete test entry with their invited email asserting `accept: ["tag:oms-external:443"]` and `deny: ["tag:open-music-studio:443", "tag:oms-external:22"]`.)*
2. Generate a **separate** Tailscale auth key tagged `tag:oms-external` (never reuse `TS_AUTHKEY`) and set `TS_EXTERNAL_AUTHKEY` in `.env` (optionally customize `TS_EXTERNAL_HOSTNAME`, default `open-music-studio-guest`).
3. Start both sidecars:
   ```bash
   docker compose --profile tailscale --profile tailscale-external up -d
   ```
   Verify declarative Serve state on the external node:
   ```bash
   docker compose exec tailscale-external tailscale serve status
   ```
4. In **Tailscale Admin Console → Machines → `open-music-studio-guest` → Share…**, create a single-use invite link or invite the guest's Tailscale account.
5. Over your **private** `:8080` URL, create a non-admin Studio account (`role: user`) in **Admin → Users** with appropriate quotas. Mandatory TOTP MFA enrollment triggers on their first sign-in.
6. Smoke-test guest route isolation against the external `https://open-music-studio-guest.<tailnet>.ts.net` URL:
   ```bash
   # All restricted endpoints MUST return HTTP 404 on the external guest listener:
   for path in /api/admin/users /api/worker/poll /api/worker-control/wake /api/worker-control/shutdown /api/stats/global /metrics /readyz /openapi.json; do
     echo "$path -> $(curl -s -o /dev/null -w '%{http_code}' "https://open-music-studio-guest.<tailnet>.ts.net${path}")"
   done
   ```
   *(If you ever sign in with an admin account on the guest URL by mistake, admin tabs and GPU controls fail safely with a notice directing you to the private studio URL.)*

---

## 4. Database Mode: SQLite WAL vs PostgreSQL

- **Default (SQLite WAL):** Zero extra containers. Runs with `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, and `foreign_keys=ON`. Suitable for solo creators and small multi-user studios (up to ~10–15 concurrent users).
- **Optional PostgreSQL:** Uncomment the `postgres` profile in `docker-compose.yml`, set `POSTGRES_PASSWORD` and `DATABASE_URL=postgresql+asyncpg://oms:<password>@postgres:5432/oms` in `.env`, and start with `docker compose --profile postgres --profile tailscale up -d`. Alembic migrations (`alembic upgrade head`) target both SQLite and PostgreSQL identically.

---

## 5a. Headless Google Colab Auto-Wake (`SERVERLESS_PROVIDER=colab` — Recommended for Colab Pro / Ultra)

Instead of opening a browser tab and clicking "Run all" before every session, Open Music Studio can automatically provision and tear down a Google Colab GPU runtime using your existing Colab subscription Compute Units (CU) via Google's official Colab API (`https://colaboratory.googleapis.com/v1beta`).

- **How it works:** When a job or batch is queued and no worker heartbeat is online, the VPS exchanges `COLAB_OAUTH_REFRESH_TOKEN` at `oauth2.googleapis.com/token`, reuses or creates a single deterministic runtime (`COLAB_RUNTIME_ID`, default `oms-worker`), validates the returned Jupyter `connectionInfo.url` against an HTTPS Google host allowlist, uploads the bundled `oms_worker.py` + hash-locked requirements from `/app/worker/`, writes secrets into a `0600` temp file (deleted immediately on boot), and starts the worker headlessly. When idle past `DEFAULT_IDLE_SHUTDOWN_MINUTES`, the worker unassigns the runtime automatically so CUs stop burning.
- **Cold-start expectation:** Expect ~2–4 minutes on the first track of a session while the fresh Colab VM installs packages and loads model weights (the Studio top bar shows `Waking GPU…`). Subsequent tracks while the runtime is warm start immediately.

### One-Time Google Cloud OAuth Setup (Long-Lived Refresh Token)
1. Open the [Google Cloud Console](https://console.cloud.google.com/), create or select a dedicated personal project, and enable the **Colab API** (`colaboratory.googleapis.com`). *(If you plan to use the optional single-file Drive archive below, also enable the **Google Drive API**.)*
2. Under **APIs & Services → OAuth consent screen**:
   - Configure the consent screen for your account.
   - **Important (avoids 7-day token expiry):** Switch the Publishing Status from **Testing** to **In Production** (or **Internal** if using Google Workspace). Personal OAuth apps left in *Testing* mode automatically expire refresh tokens every 7 days.
3. Under **APIs & Services → Credentials → Create Credentials → OAuth client ID**, create a **Desktop app** client and copy the **Client ID** and **Client Secret**.
4. Run a one-time OAuth authorization locally on your workstation requesting `access_type=offline` and `prompt=consent` with scope `https://www.googleapis.com/auth/colaboratory` (add `https://www.googleapis.com/auth/drive.readonly` **only** if using `COLAB_WEIGHTS_DRIVE_FILE_ID`). Never paste your client secret or refresh token into chat logs or commit them to git.
5. Add these variables to your VPS Dockge `.env` (`chmod 600 .env`) and restart the `app` container:
   ```bash
   SERVERLESS_PROVIDER=colab
   SERVERLESS_WAKE_COOLDOWN_SECONDS=30
   COLAB_OAUTH_CLIENT_ID="<your-client-id>"
   COLAB_OAUTH_CLIENT_SECRET="<your-client-secret>"
   COLAB_OAUTH_REFRESH_TOKEN="<your-refresh-token>"
   COLAB_PUBLIC_WORKER_URL="https://<PUBLIC_WORKER_DOMAIN>"
   COLAB_GPU_TYPE=L4
   COLAB_RUNTIME_SHAPE=SHAPE_STANDARD
   COLAB_RUNTIME_ID=oms-worker
   COLAB_WORKER_ID=colab-auto-1
   # Verified Drive archive mode (recommended, fail-closed):
   COLAB_WEIGHTS_DRIVE_FILE_ID="<file-id>"
   COLAB_DRIVE_OAUTH_REFRESH_TOKEN="<separate-drive-readonly-refresh-token>"
   COLAB_EXPECTED_MANIFEST_SHA256="<64-hex-sha256-of-model-manifest.json>"
   # OR set true ONLY for initial first-time Hugging Face download before pinning a manifest:
   COLAB_ALLOW_UNVERIFIED_WEIGHTS=false
   ```

### Model Weight Caching & Fail-Closed Manifest Check
- **Verified Drive archive (recommended, fail-closed):** Place a single tar archive of your verified model cache with `model-manifest.json` at its root in a dedicated folder on Google Drive. Supply a **separate `drive.readonly`-only** refresh token (`COLAB_DRIVE_OAUTH_REFRESH_TOKEN` — so the control-plane `colaboratory` token never enters the GPU VM) and pin `COLAB_EXPECTED_MANIFEST_SHA256` to the exact 64-hex SHA-256 of `model-manifest.json`. The bootstrapper downloads with strict HTTPS/Google-host redirect guards (stripping `Authorization` cross-origin and rejecting HTML interstitials), enforces tar member/size/total-byte bounds, verifies the manifest hash before relocating it to `/tmp/oms-manifest/model-manifest.json`, and swaps into `/tmp/oms-model-cache`.
- **Direct Hugging Face boot (initial setup only):** Leave `COLAB_WEIGHTS_DRIVE_FILE_ID` blank and explicitly set `COLAB_ALLOW_UNVERIFIED_WEIGHTS=true` only while downloading weights and generating your pinned `model-manifest.json`. Once pinned, switch back to `COLAB_ALLOW_UNVERIFIED_WEIGHTS=false` with the verified Drive archive.
- **Commit SHA pin:** `OMS_ACESTEP_COMMIT_SHA` (or `COLAB_ACESTEP_COMMIT_SHA`) sets the exact 40-char ACE-Step 1.5 commit SHA enforced during bootstrap.
- **Fail-closed verification:** `oms_worker.py` verifies `OMS_MODEL_SHA256_MANIFEST` and rejects unverified weights unless explicitly opted in. See `docs/SBOM-ML-BOM.md` Section 4 for generating your SHA-256 manifest.

### Manual Wake & Hard-Stop Controls (Admin)
- **Manual Wake:** `POST /api/worker-control/wake` (admin-only, audited as `worker.wake_requested`).
- **Graceful Drain:** Top Bar **Drain & Shut Down GPU** (`POST /api/worker-control/shutdown`) lets any in-flight job finish before calling `google.colab.runtime.unassign()`.
- **Immediate Hard-Stop:** `POST /api/worker-control/shutdown?force=true` or `POST /api/admin/worker/shutdown?force=true` calls `DELETE /v1beta/runtimes/{COLAB_RUNTIME_ID}` immediately — useful if a runtime stalls during boot or appears hung. Calling either route with no online worker row also triggers `DELETE /v1beta/runtimes/{COLAB_RUNTIME_ID}` when `SERVERLESS_PROVIDER=colab`.

---

## 5b. Manual Google Colab Notebook (`worker/colab_worker.ipynb`)

If you prefer running Colab interactively with `SERVERLESS_PROVIDER=none`:

1. Open `worker/colab_worker.ipynb` in Google Colab and select an **L4 (24 GB)** or **A100** runtime.
2. In Cell 1, decide whether to mount an isolated Google Drive cache (`USE_DRIVE_CACHE = True`, scoped strictly to `/content/drive/MyDrive/oms_model_cache_isolated`) or keep `USE_DRIVE_CACHE = False` for ephemeral SSD only. **Do not mount a personal Google Drive containing sensitive files.** *(For headless operation with narrower Drive access, prefer Section 5a above.)*
3. Cell 1 sets `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1` before importing PyTorch; Cell 2 enforces fail-closed 40-character commit SHA pinning (`OMS_ACESTEP_COMMIT_SHA=2e59c9d00d62c86ddb3d3b779203a20663f001f7`), automatically selects the matching hash-locked dependency file (`worker/requirements-gpu.txt` for Python 3.12 or `worker/requirements-gpu-py313.txt` for Python 3.13 / Colab), and imports the canonical `verify_model_weight_manifest` from `oms_worker.py` (rejecting cache symlinks and any unlisted non-.lock files, and **failing closed** if `OMS_MODEL_SHA256_MANIFEST` is unset; set `OMS_ALLOW_UNVERIFIED_WEIGHTS=true` only during initial weight download before generating your SHA-256 manifest).
4. Supply `OMS_WORKER_URL=https://<PUBLIC_WORKER_DOMAIN>` and `OMS_WORKER_TOKEN` via **Colab Secrets** (never hardcode tokens in notebook cells).
5. Start Cell 4. Confirm the Top Bar GPU pill turns sage-green (`GPU Ready`).
6. **Compute Unit Protection:**
   - Default idle auto-shutdown is `15 minutes` (`DEFAULT_IDLE_SHUTDOWN_MINUTES`).
   - Hard session safety caps (`OMS_MAX_SESSION_CU=25.0`, `OMS_MAX_SESSION_WALL_SECONDS=14400`) and a `finally: runtime.unassign()` guard prevent runaway billing even on crash.
   - Clicking **Shut Down GPU** in the web UI drains any active job cleanly and shuts down the Colab runtime automatically.

---

## 5c. Running the Model Locally (Without Google Colab)

You can run the exact same stateless worker on your own Linux or Windows/WSL2 machine with an NVIDIA CUDA GPU instead of Google Colab (`SERVERLESS_PROVIDER=none`). **No Google Drive or cloud account is required** — model weights stay on your local SSD (`OMS_LOCAL_CACHE_DIR`).

### Hardware & System Requirements
- **GPU:** NVIDIA CUDA GPU with **12–16 GB VRAM minimum** recommended (**24 GB** ideal for longer tracks). ACE-Step 1.5 and Demucs (`htdemucs`) automatically unload sequentially between jobs to fit on a single GPU.
- **Software:** Python `3.12` or `3.13` (matching the provided hash-locked GPU requirement files), CUDA-enabled PyTorch, `git`, and `ffmpeg`.
- **Disk:** ~15–20 GB free for ACE-Step 1.5, Qwen 5Hz-LM, and Demucs model checkpoints.

### Setup Steps
1. Create a virtual environment and install the worker plus hash-pinned GPU dependencies from `worker/requirements-gpu.txt`:
   ```bash
   python3.12 -m venv .venv-worker
   source .venv-worker/bin/activate
   pip install --require-hashes -r worker/requirements-gpu.txt
   pip install --no-deps -e ./worker
   ```
   *(The lockfiles target Linux `x86_64` with explicit `torch`, `torchvision`, and `torchaudio` pins: `worker/requirements-gpu.txt` for Python 3.12 and `worker/requirements-gpu-py313.txt` for Python 3.13 / Colab. Match your CUDA driver build if installing on Windows/WSL2 or another platform.)*
2. Clone and install upstream **ACE-Step 1.5** at the verified commit SHA:
   ```bash
   git clone --depth 1 https://github.com/ACE-Music/ACE-Step-1.5.git ./ACE-Step-1.5
   git -C ./ACE-Step-1.5 fetch --depth 1 origin 2e59c9d00d62c86ddb3d3b779203a20663f001f7
   git -C ./ACE-Step-1.5 checkout --detach 2e59c9d00d62c86ddb3d3b779203a20663f001f7
   pip install --no-build-isolation --no-deps ./ACE-Step-1.5
   ```
   *(If running Python `3.13`, add `--ignore-requires-python` to the `pip install` command above because upstream ACE-Step 1.5 declares `requires-python>=3.11,<3.13`.)*
3. Export your worker configuration and start the worker:
   ```bash
   export OMS_WORKER_URL="https://worker.example.com"
   export OMS_WORKER_TOKEN="<your-worker-bearer-token>"
   export OMS_WORKER_ID="local-gpu-1"
   export OMS_IDLE_SHUTDOWN_MINUTES="0"
   export OMS_MAX_SESSION_CU="0"
   export OMS_MAX_SESSION_WALL_SECONDS="0"
   export OMS_LOCAL_CACHE_DIR="$HOME/.cache/oms-model-cache"
   export OMS_MODEL_SHA256_MANIFEST="/path/to/model-manifest.json"
   export TORCH_FORCE_WEIGHTS_ONLY_LOAD="1"
   python worker/oms_worker.py --engine gpu
   ```
   - **Fail-closed weight verification:** Set `OMS_MODEL_SHA256_MANIFEST` to a JSON object mapping every model weight, tokenizer, and config relative path (all non-.lock files) inside `OMS_LOCAL_CACHE_DIR` to its 64-hex SHA-256 digest. Set `OMS_ALLOW_UNVERIFIED_WEIGHTS="true"` **only** during initial first-time weight download before generating your manifest.
   - **Same-machine local dev:** If the worker runs on the same host as the control plane without TLS, set `OMS_WORKER_URL="http://127.0.0.1:8000"` and `OMS_ALLOW_INSECURE_LOCALHOST="true"` (only loopback hosts are allowed over plain HTTP).
   - **No auto-shutdown:** Setting `OMS_IDLE_SHUTDOWN_MINUTES="0"`, `OMS_MAX_SESSION_CU="0"`, and `OMS_MAX_SESSION_WALL_SECONDS="0"` disables idle shutdown and Colab session caps so the local worker stays listening indefinitely (`google.colab.runtime.unassign()` is safely skipped outside Colab).
   - **Persistent model cache:** Setting `OMS_LOCAL_CACHE_DIR` keeps checkpoints on persistent disk instead of `/tmp` (which is often a small `tmpfs` on Linux).

---

## 5d. Serverless 0-Idle GPU Worker (Modal / Custom Webhook)

Instead of manually starting a Google Colab notebook before each session, Open Music Studio can automatically wake a serverless GPU worker when a job or batch is enqueued and scale back to **0 GPUs (\$0/hr)** once idle. The backend uses a provider-agnostic HTTPS webhook interface (`backend/oms/serverless.py`), with **Modal** shipped as the first built-in adapter (`worker/modal_worker.py`). Existing Colab and local GPU workers continue to work unchanged.

### Modal Setup (One-Time)
1. Install and authenticate the Modal CLI on your workstation:
   ```bash
   pip install modal
   modal setup
   ```
2. Create two **separate least-privilege Modal secrets** (never share `OMS_WORKER_TOKEN` with the public wake endpoint). Prefer the **Modal Dashboard Secrets UI** or `--from-dotenv` from `chmod 600` temporary files (delete them immediately afterward) so secrets never land in shell history:
   ```bash
   # Public wake endpoint secret (SERVERLESS_WAKE_TOKEN >=32 random chars ONLY):
   modal secret create oms-wake-secrets --from-dotenv /path/to/modal-wake.env
   rm -f /path/to/modal-wake.env
   ```
3. Bootstrap model weights once into the persistent `oms-model-cache` Volume and generate the SHA-256 manifest into the separate `oms-model-manifest` Volume (manual trust-on-first-use step; refuses to overwrite an existing manifest unless `--force` is passed):
   ```bash
   modal run worker/modal_worker.py::bootstrap_weights
   ```
   Copy the printed `manifest_sha256` digest from step 3, then create the GPU worker secret containing `OMS_WORKER_URL`, `OMS_WORKER_TOKEN`, and `OMS_EXPECTED_MANIFEST_SHA256`:
   ```bash
   modal secret create oms-worker-secrets --from-dotenv /path/to/modal-worker.env
   rm -f /path/to/modal-worker.env
   ```
4. Deploy the single-container CPU wake endpoint (`max_containers=1`, `scaledown_window=90`) + single-container L4 GPU worker (`max_containers=1`, `scaledown_window=60`), built from a digest-pinned `python:3.12.9-slim-bookworm` base image and version-pinned `git`/`ffmpeg` apt packages:
   ```bash
   modal deploy worker/modal_worker.py
   ```
   Copy the printed `wake_worker` HTTPS URL.
5. Configure your VPS control-plane `.env` and restart the `app` container:
   ```bash
   SERVERLESS_PROVIDER=modal
   SERVERLESS_WAKE_URL="https://<your-modal-workspace>--open-music-studio-worker-wake-worker.modal.run"
   SERVERLESS_WAKE_TOKEN="<same-wake-token>"
   SERVERLESS_WAKE_COOLDOWN_SECONDS=30
   ```
   *(For custom providers such as RunPod Serverless, set `SERVERLESS_PROVIDER=webhook` and point `SERVERLESS_WAKE_URL` at any HTTPS endpoint verifying the webhook contract below.)*

### Wake Webhook Security Contract
- **Method & headers:** `POST` JSON (`{"event":"oms.worker.wake","reason":"...","queued_jobs":1,"timestamp":<unix_sec>,"nonce":"<random>"}`) with `X-OMS-Timestamp: <unix_sec>`, `X-OMS-Nonce: <urlsafe_nonce>`, and `X-OMS-Signature: sha256=<hmac_sha256_hex>` signed over `<timestamp>.<nonce>.<raw_body>`. The raw `SERVERLESS_WAKE_TOKEN` is never transmitted on the wire.
- **Control-plane SSRF & abuse protections:** `Settings.is_production()` fails closed for any `APP_ENV` outside `development`/`dev`/`test`/`testing`/`local`. Production requires `https://`, blocks embedded URL credentials, blocks non-canonical numeric literals and loopback/private/link-local/CGNAT/NAT64 targets, performs a single DNS lookup and pins the validated IP with RFC-compliant bracketed IPv6 `Host` headers and IDNA-encoded TLS SNI (`sni_hostname`, omitted for IP literals), disables HTTP redirects (`follow_redirects=False`), streams responses without buffering the body, enforces a 10-second timeout, prevents duplicate in-flight wakes, applies bounded exponential backoff on wake failures (default `5s` up to `SERVERLESS_WAKE_COOLDOWN_SECONDS`) with sequence-token ownership so stale failures never flicker the UI, enforces a per-user `120s` cooldown and audit events (`batch.paused`, `batch.resumed`) on batch pause/resume, and scrubs secrets from logs.
- **Worker-side protections:** `modal_worker.py` isolates `oms-wake-secrets` (`SERVERLESS_WAKE_TOKEN` only) from `oms-worker-secrets` (`OMS_WORKER_URL`, `OMS_WORKER_TOKEN`, `OMS_EXPECTED_MANIFEST_SHA256`), runs `wake_worker` with `max_containers=1` and `scaledown_window=90`, caps incoming bodies at 4 KB with a 5-second pre-auth read timeout (`HTTP 408` on timeout, `HTTP 413` if oversized), enforces a strong `>=32`-character non-placeholder `SERVERLESS_WAKE_TOKEN`, verifies ASCII timestamp skew (`±30s`, full `60s` window strictly shorter than `scaledown_window=90`), nonce format, a bounded replay cache plus a shared `oms-wake-nonces` Modal `Dict` surviving container cold starts, HMAC signature using UTF-8 constant-time comparison, and JSON payload binding (`event == "oms.worker.wake"` and `body.nonce == X-OMS-Nonce`) before spawning the GPU container. Rejections log causes internally with generic HTTP 401/400/408/413/503 bodies (`503 service_unavailable` on transient shared-store or spawn errors without burning the local nonce). Both Modal Volumes mount read-only at runtime with `OMS_EXPECTED_MANIFEST_SHA256` manifest verification, `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, and per-file SHA-256 verification across all non-`.lock` files.
- **Manual trigger (Admin):** `POST /api/worker-control/wake` (admin-only, audited as `worker.wake_requested`).

---

## 6. Monitoring, Alerts, Backups & User Data Erasure

### Health, Metrics & Alert Thresholds
- `GET /healthz`: Process liveness probe (`200 OK`).
- `GET /readyz`: Verifies database queryability and writable `STORAGE_ROOT`.
- `GET /metrics`: Private Prometheus metrics restricted to loopback or requests authenticated via `Authorization: Bearer <METRICS_BEARER_TOKEN>` (blocked on public `:443`).
- **Recommended Prometheus Alert Rules:**
  - `increase(oms_auth_failures_total[15m]) >= 10` — Alert on suspected Studio credential/TOTP brute-force activity.
  - `increase(oms_worker_auth_failures_total[5m]) >= 5` — Alert immediately on unauthorized probes or misconfigured tokens hitting public `/api/worker/*`.
- **Optional External Scheduler Telemetry (`ASOF_SPOOL_DIR`):** Leave blank for standard deployments. Operators running an external 3-state scheduler observatory can point `ASOF_SPOOL_DIR` to a mounted spool path to emit `started`/`succeeded`/`failed` housekeeping telemetry.

### Backups
Back up two directories on a daily encrypted schedule:
- `./data/` (SQLite WAL checkpointed backup via `sqlite3 oms.db ".backup ..."` or `pg_dump` if using PostgreSQL).
- `./storage/` (UUID audio seeds, master tracks, stems, and peak files).

### Retention & Dry-Run Ad-Hoc Cleanup
- Configure automated daily retention windows under **Admin → Housekeeping** (failed temp files, unstarred tracks, unused stems, expired sessions).
- Before any manual ad-hoc cleanup deletes files, run **Dry-Run Preview** to inspect exact target counts and reclaimed bytes, then confirm deletion using the generated one-time `dry_run_token`.

### User Data-Erasure Procedure (Offboarding / Deletion Request)
To completely erase a user's stored audio and personal data:
1. In **Admin → Users**, disable the user account immediately (revokes all active sessions).
2. Remove the user from `group:open-music-users` in your Tailscale ACL policy (or, for external Node Sharing guests, revoke their share on `open-music-studio-guest` in **Tailscale Admin Console → Machines**).
3. Delete the user's tracks, stems, audio seeds, drafts, and workspaces via Admin/CLI and remove their per-user storage directories (`storage/{seeds,tracks,stems,peaks}/<user_uuid>/`) on the VPS host.
4. Note that tamper-evident `audit_events` retain minimal non-content security metadata (`actor_user_id` UUID, action, timestamp) to preserve hash-chain integrity; verify the chain afterward via **Admin → Audit → Verify Hash Chain**.
5. Prune any expired offline backups on your normal encrypted backup retention schedule.
