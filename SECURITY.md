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

- **Network isolation:** The Studio web UI and `/api/*` endpoints are intended for private access behind a scoped Tailscale tailnet (`infra/tailscale/acl-template.json`), never directly on the public internet.
- **Worker ingress separation:** The public HTTPS worker listener (`:8443`) exposes **only** `/api/worker/*` and returns `404` for every other path (`infra/nginx/nginx.conf`).
- **Authentication & MFA:** Argon2id password hashing, mandatory RFC 6238 TOTP MFA with Argon2id-hashed single-use recovery codes, `HttpOnly`/`Secure`/`SameSite=Lax` sessions, and CSRF protection on state-changing routes.
- **Prompt & model-loading hardening:** Both user `caption`/`style` prompts and non-instrumental `lyrics` are StruQ-framed inside `<oms_user_data>` delimiters when LLM planning is enabled, and `lyrics` undergo Unicode/token, nested-bracket, and role-header sanitization prior to inference. PyTorch deserialization enforces `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1` with an explicit NumPy DType allowlist for `htdemucs`. Both `worker/colab_worker.ipynb` and the local CLI GPU worker (`worker/oms_worker.py`) enforce fail-closed SHA-256 weight manifest verification and a strict cache allowlist rejecting any unlisted non-.lock file or symlink; `worker/colab_worker.ipynb` pins upstream ACE-Step 1.5 to an exact 40-char commit SHA.
- **Secrets hygiene:** All secrets are supplied via environment variables or Google Colab Secrets (`OMS_WORKER_TOKEN`); bearer tokens are scrubbed from worker logs and failure messages.

## Out of Scope / Operator Responsibilities

- Compromised operator hosts, Tailscale accounts, or Google Colab accounts
- Misconfigured `.env` secrets, weakened `TRUSTED_PROXIES`, or disabling `COOKIE_SECURE`
- Third-party upstream model weights or cloud provider outages
