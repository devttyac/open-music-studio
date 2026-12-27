# Security Policy

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately through GitHub Security Advisories for **devttyac/open-music-studio**:

https://github.com/devttyac/open-music-studio/security/advisories/new

Do **not** open a public GitHub issue for security bugs, credential exposure, authentication bypasses, or remote code execution findings.

Include in your report:

- Affected component (`backend/`, `frontend/`, `worker/`, or `infra/`)
- Steps to reproduce or minimal proof of concept
- Impact assessment and suggested remediation (if known)
- Use synthetic test vectors only; never submit live credentials, tokens, or private infrastructure details

## Supported Versions

| Version | Supported |
| --- | --- |
| `main` (v1.x) | Yes |
| Older commits / forks | Best effort |

## Security Architecture Highlights

- **Network isolation:** The Studio web UI and `/api/*` endpoints are intended for private access behind a scoped Tailscale tailnet (`infra/tailscale/acl-template.json`), never directly on the public internet. External collaborators can be onboarded without joining the operator's personal tailnet via the opt-in `tailscale-external` Node Sharing sidecar and dedicated `nginx-external` guest listener (`--profile tailscale-external`, `infra/tailscale/acl-external-sharing.json`, `infra/nginx/nginx-external.conf`), isolated on the `oms_external_edge` Docker bridge network with zero network path to `app:8000`, `nginx:8080`, `nginx:8443`, or `postgres`, zero TLS private keys mounted in `nginx-external`, and HTTP `404` hard-blocking of `/api/admin/*`, `/api/worker/*`, `/api/worker-control/*`, `/api/stats/global`, `/api/stats/admin`, `/metrics`, `/readyz`, `/api/docs`, `/openapi.json`, and `/redoc`.
- **Worker ingress separation:** The public HTTPS worker listener (`:8443`) exposes **only** `/api/worker/*` and returns `404` for every other path (`infra/nginx/nginx.conf`).
- **Authentication & MFA:** Argon2id password hashing, mandatory RFC 6238 TOTP MFA with Argon2id-hashed single-use recovery codes, `HttpOnly`/`Secure`/`SameSite=Lax` sessions, and CSRF protection on state-changing routes.
- **Prompt & model-loading hardening:** Both user `caption`/`style` prompts and non-instrumental `lyrics` are StruQ-framed inside `<oms_user_data>` delimiters when LLM planning is enabled, and `lyrics` undergo Unicode/token, nested-bracket, and role-header sanitization prior to inference. PyTorch deserialization enforces `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1` with an explicit NumPy DType allowlist for `htdemucs`. Headless Colab Auto-Wake (`backend/oms/colab_adapter.py`), `worker/colab_worker.ipynb`, `worker/modal_worker.py`, and the local CLI GPU worker (`worker/oms_worker.py`) enforce fail-closed SHA-256 weight manifest verification and a strict cache allowlist rejecting any unlisted non-.lock file or symlink; ACE-Step 1.5 is pinned to an exact 40-char commit SHA.
- **Serverless wake & Drive least-privilege:** Headless Colab Auto-Wake validates returned Jupyter `connectionInfo.url` values against a strict HTTPS Google runtime proxy allowlist (`.prod.googleusercontent.com`, `.prod.r.colab.dev`, `.colab.research.google.com`, `.colab.google.com`) with DNS pinning and no-redirect WSS handshakes, keeps the `colaboratory` OAuth token strictly inside the VPS control plane (minting a separate `drive.readonly`-only token when `COLAB_WEIGHTS_DRIVE_FILE_ID` is used), enforces pinned `COLAB_EXPECTED_MANIFEST_SHA256` verification before loading Drive tar archives (with strict tar bomb/traversal/symlink guards), passes bootstrap secrets via a `0600` temp file (deleted immediately on startup or failure), and supports explicit runtime deletion via `DELETE /v1beta/runtimes/{id}`. Modal/webhook auto-wake (`backend/oms/serverless.py`, `worker/modal_worker.py`) isolates `SERVERLESS_WAKE_TOKEN` from `OMS_WORKER_TOKEN` with HMAC-SHA256 + nonce signing and single-lookup DNS-pinned SSRF protection.
- **Secrets hygiene:** All secrets are supplied via environment variables, Google Colab Secrets (`OMS_WORKER_TOKEN`), or Modal isolated secrets; OAuth, proxy, wake, and bearer tokens are scrubbed from worker/backend logs and failure messages.

## Out of Scope / Operator Responsibilities

- Compromised operator hosts, Tailscale accounts, or Google Colab accounts
- Misconfigured `.env` secrets, weakened `TRUSTED_PROXIES`, or disabling `COOKIE_SECURE`
- Third-party upstream model weights or cloud provider outages
