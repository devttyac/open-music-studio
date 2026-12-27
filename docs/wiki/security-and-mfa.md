# Open Music Studio — Security, MFA & Administration Guide

This guide documents account security, mandatory TOTP multi-factor authentication, encryption key and worker token rotation, per-user restrictions, tamper-evident audit verification, and incident response.

---

## 1. Mandatory TOTP MFA Enrollment (RFC 6238)

Every Open Music Studio user must enroll a TOTP authenticator app (e.g., 1Password, Bitwarden, Apple Passwords, Authy, or Google Authenticator) before accessing any studio view or API:

1. Sign in with your email and password.
2. Scan the QR code (or copy the setup key) into your authenticator app.
3. Enter the current 6-digit code to verify enrollment.
4. **Save Your 10 Single-Use Recovery Codes Immediately:**
   - Recovery codes are displayed **once** upon enrollment and stored exclusively as irreversible Argon2id hashes on the server.
   - Store them in your password manager or offline vault.
   - Each code works once. If fewer than 3 unused codes remain, regenerate recovery codes or request an MFA reset from an administrator.

### Lost Authenticator Recovery
- **With a Recovery Code:** Click **Use Recovery Code** on the MFA prompt and enter one unused code. The event is logged in the audit trail.
- **Without Recovery Codes:** Contact a Studio Administrator to execute **Reset MFA** on your account. Your existing sessions are revoked immediately and your next sign-in requires fresh QR enrollment.

---

## 2. Password, Session, Proxy & CSRF Controls

- **Password Hashing:** All passwords are stored using **Argon2id**. Plaintext passwords are never logged or persisted.
- **Session Cookies:** Sessions use server-side revocable tokens stored as SHA-256 hashes in the database and transmitted in `HttpOnly`, `Secure`, `SameSite=Lax` cookies.
- **CSRF Protection:** Every state-changing API request (`POST`, `PUT`, `PATCH`, `DELETE`) requires a valid `X-CSRF-Token` header tied to the active session.
- **Brute-Force Rate Limiting:** Both `/api/auth/login` and `/api/auth/mfa/*` are rate-limited at Nginx (keyed per Tailscale user identity with client-IP fallback) and inside FastAPI (`429` sliding-window lockout + audit log + `oms_auth_failures_total` metric).
- **Trusted Proxy Boundary & Guest Listener Isolation:** Nginx unconditionally overwrites `X-Real-IP` and `X-Forwarded-For` with `$remote_addr` on public `:8443` (anti-spoofing). On internal Tailscale Studio listeners (`nginx:8080` private and the dedicated `nginx-external:8081` isolated external guest container), Nginx forwards `X-Forwarded-Proto: https` and overwrites both `X-Real-IP` and `X-Forwarded-For` with the rightmost valid IPv4/IPv6 hop injected by Tailscale Serve (`$tailscale_client_ip`) so per-user rate limiting and audit IPs remain accurate while stripping any client-spoofed leftmost hops; FastAPI honors proxy headers only from CIDRs listed in `TRUSTED_PROXIES`. On `nginx-external:8081` (which has zero `:8080`/`:8443` listeners and zero TLS private keys mounted), Nginx hard-blocks `/api/admin/*`, `/api/worker/*`, `/api/worker-control/*`, `/api/stats/global`, `/api/stats/admin`, `/metrics`, `/readyz`, `/api/docs`, `/openapi.json`, and `/redoc` with HTTP `404`.
- **Strict Tenant Isolation (Anti-IDOR):** Users can view, stream, edit, and delete only their own workspaces, drafts, tracks, stems, seeds, and batches. Cross-user resource ID probes return HTTP `404`.

---

## 3. Secret & Key Rotation Procedures

### Zero-Downtime MFA Encryption Key Rotation (`MFA_ENCRYPTION_KEY`)
TOTP secrets at rest are encrypted using a dedicated `MFA_ENCRYPTION_KEY` (separate from `SESSION_SECRET`). To rotate without forcing users to re-enroll:
1. Move the current `MFA_ENCRYPTION_KEY` value into `MFA_ENCRYPTION_KEY_PREVIOUS` in `.env`.
2. Generate and set a fresh 64-hex-char `MFA_ENCRYPTION_KEY` in `.env`.
3. Restart `app` (`docker compose up -d app`) so existing TOTP rows continue decrypting seamlessly via `MFA_ENCRYPTION_KEY_PREVIOUS`.
4. Re-encrypt all stored TOTP secrets under the new key:
   ```bash
   docker compose exec app python -m oms.cli rotate-mfa-key
   ```
5. Clear `MFA_ENCRYPTION_KEY_PREVIOUS=` in `.env` and restart `app`.

### Zero-Downtime Worker Token Rotation (`WORKER_BEARER_TOKEN_NEXT`)
Worker requests authenticate via constant-time comparison (`hmac.compare_digest`). For multi-worker deployments, `WORKER_TOKENS_JSON` maps individual `worker_id` entries to distinct tokens. To rotate `WORKER_BEARER_TOKEN` with zero downtime:
1. Generate a new 48-byte URL-safe token and set `WORKER_BEARER_TOKEN_NEXT=<new_token>` in `.env`, then restart `app`.
2. Update `OMS_WORKER_TOKEN` in Google Colab Secrets (manual notebook), Modal `oms-worker-secrets`, or restart the Headless Colab / local GPU worker so it receives the new token.
3. Promote the new token to `WORKER_BEARER_TOKEN`, clear `WORKER_BEARER_TOKEN_NEXT=`, and restart `app`.

### Rotating Headless Colab OAuth Credentials & Serverless Wake Tokens
- **Headless Colab (`SERVERLESS_PROVIDER=colab`):** Revoke the old OAuth grant at [Google Account Permissions](https://myaccount.google.com/permissions) (or rotate the Desktop OAuth Client Secret in Google Cloud Console), generate a fresh refresh token, update `COLAB_OAUTH_CLIENT_SECRET` / `COLAB_OAUTH_REFRESH_TOKEN` (and separate `drive.readonly`-only `COLAB_DRIVE_OAUTH_REFRESH_TOKEN` if using Drive archive caching) in `.env`, and restart `app`. Use **In Production** consent screen mode to prevent 7-day automatic expiry. The backend validates every returned Jupyter `connectionInfo.url` against a strict HTTPS Google runtime proxy allowlist with DNS pinning and no-redirect WSS handshakes, keeps the `colaboratory` token off the Colab VM, verifies `COLAB_EXPECTED_MANIFEST_SHA256` before installing cached weights, scrubs raw/URL-encoded/JSON/base64 secrets from logs, and passes bootstrap secrets through a `0600` temp file (deleted immediately on startup or spawn failure).
- **Modal / Custom Webhook (`SERVERLESS_PROVIDER=modal|webhook`):** Update `SERVERLESS_WAKE_TOKEN` in both the provider secret (`oms-wake-secrets` on Modal) and VPS `.env`, then restart `app`. The public wake endpoint never receives `OMS_WORKER_TOKEN`.

---

## 4. Upload & Prompt Safety Controls

- **Audio Uploads:** Every uploaded or recorded clip undergoes magic-byte signature inspection, size (`<= 50 MB`) and duration (`<= 8 min`) enforcement, and full `ffmpeg` re-encoding to 48 kHz PCM WAV with all container metadata stripped (`-map_metadata -1`). Files are saved under random UUIDv4 filenames outside executable paths.
- **Prompt Isolation (StruQ):** User prompts and lyrics are wrapped in a structured JSON + `<oms_user_data>` XML envelope (`build_struq_envelope`). `AceStep15Engine` reads strictly from `payload["struq"]`, prepends a data-only framing instruction for Qwen 5Hz-LM, and fails closed if unframed flat prompt keys are supplied. Neither backend nor worker uses `shell=True`, `eval`, or `exec`.

---

## 5. Administrator Controls & Tamper-Evident Audit Logs

Administrators manage user governance from the **Admin** view:

- **Account Controls:** Create users, disable/enable accounts (disabling revokes all active sessions immediately), trigger password reset, and reset MFA.
- **Per-User Quotas & Feature Flags:** Set individual limits for daily/monthly jobs, max batch size, monthly estimated CU / GPU-minute budget, storage quota (MB), and toggle access to **Covers**, **4-Stem Splits**, and **Bulk Batches**.
- **Tamper-Evident Audit Log:**
  - All authentication, MFA, administrative, worker shutdown, and cleanup events append to `audit_events` with a cryptographic `SHA-256` hash chain (`entry_hash = SHA-256(prev_hash || canonical_payload)`).
  - Secrets, passwords, TOTP keys, recovery codes, and bearer tokens are scrubbed before insertion.
  - Export filtered audit trails as **JSONL** or **CSV**, and run **Verify Hash Chain** to confirm zero post-hoc alteration or deletion of audit rows.

---

## 6. Security Incident-Response Runbook

| Incident Scenario | Immediate Containment (< 5 min) | Follow-Up & Recovery |
|---|---|---|
| **Suspected `OMS_WORKER_TOKEN` leak or spike in `oms_worker_auth_failures_total`** | 1. Replace `WORKER_BEARER_TOKEN` in `.env` (clear `WORKER_BEARER_TOKEN_NEXT`) and restart `app` to invalidate the leaked token immediately.<br>2. Click **Shut Down GPU** and terminate active Colab sessions. | Inspect Nginx `:8443` access logs and `audit_events`; rotate Colab Secret; verify no unauthorized completed tracks/jobs were injected during the exposure window. |
| **Compromised Studio user account or stolen TOTP device** | 1. Disable the user in **Admin → Users** (immediately revokes all sessions).<br>2. Remove the user from `group:open-music-users` in Tailscale ACLs (or revoke their Node Sharing invite on `open-music-studio-guest` for external guests). | Audit `audit_events` for the actor UUID; execute password reset + **Reset MFA** before re-enabling access. |
| **Anomalous Colab Compute Unit (CU) burn** | 1. Click Top Bar **Shut Down GPU** (`POST /api/worker-control/shutdown`) or invoke `POST /api/worker-control/shutdown?force=true` (`DELETE /v1beta/runtimes/{COLAB_RUNTIME_ID}` for Headless Colab).<br>2. Open Google Colab **Runtime → Manage sessions** to confirm zero active VMs remain. | Review `OMS_MAX_SESSION_CU`, `OMS_MAX_SESSION_WALL_SECONDS`, and `DEFAULT_IDLE_SHUTDOWN_MINUTES`; inspect queued/retried jobs in **Admin**. |
| **Suspected `COLAB_OAUTH_REFRESH_TOKEN` or client secret leak** | 1. Revoke access immediately at Google Account Permissions.<br>2. Call `POST /api/worker-control/shutdown?force=true` (or delete the runtime in Colab UI) and set `SERVERLESS_PROVIDER=none` in `.env` until rotated. | Rotate the OAuth Client Secret in Google Cloud Console, inspect `audit_events` for unexpected `worker.wake_requested` events, and issue a new refresh token. |
| **`audit_events` hash-chain verification failure** | 1. Snapshot `./data/oms.db` (or `pg_dump`) and container logs immediately for forensic preservation.<br>2. Suspend untrusted admin access and rotate `SESSION_SECRET` + `MFA_ENCRYPTION_KEY`. | Identify the first broken `seq_id`, compare against daily encrypted backups, and investigate host/VPS access logs. |
