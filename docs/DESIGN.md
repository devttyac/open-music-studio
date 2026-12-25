# Open Music Studio — Architecture & Visual Design Contract

**Document Status:** Baseline v1.0 (Checkpoint 1 — Architecture & Visual Design Contract)
**Design Type:** New Development (Clean-Room Standalone Public Repository)
**Requirements Baseline:** `docs/PRD.md` (`FR-01`–`FR-12`, `NFR-01`–`NFR-14`)

---

## Document Section Contracts (DP-DOC)

| Section | Purpose | Permitted Content | Excluded Content | Authoritative Source | Update Triggers | Completion Criteria |
|---|---|---|---|---|---|---|
| 1. Visual Design System (Style 6) | Lock OKLCH tokens, typography, surfaces, spacing, contrast, and brand logo slot. | Verified Light/Dark CSS tokens, layout geometry, WCAG AA pairs, logo slot spec. | Ad-hoc overrides or unapproved styles. | Approved Style 6 prototype (`Modern Studio Craft`). | Approved visual revision or logo asset drop. | All Light/Dark tokens match approved Style 6 verbatim; logo slot defined. |
| 2. System Topology & Network Isolation | Define Docker Compose services, Nginx split ingress, Tailscale sidecar, and Colab worker flow. | ASCII topology, port/listener boundaries, ACL contract, storage layout. | Real personal IPs, hostnames, or secrets. | `PRD.md` (`NFR-07`, `NFR-11`, `FR-09`). | Topology or ingress policy change. | Public vs private trust boundaries are unambiguous and zero-leak. |
| 3. Database Schema | Define portable SQLAlchemy 2.0 + Alembic schema for SQLite WAL and PostgreSQL. | Tables, columns, constraints, indexes, parity rules. | Unindexed hot queries or DB-specific hacks without parity fallback. | `PRD.md` (`FR-01`–`FR-12`, `NFR-01`–`NFR-14`). | Schema migration or new domain entity. | All 15 tables cover every FR/NFR data requirement. |
| 4. API, SSE & Worker Protocol Contracts | Specify REST, SSE, and `/api/worker/*` endpoints, payloads, status codes, and errors. | Routes, auth/CSRF rules, request/response schemas, failure codes. | Undocumented hidden endpoints. | `PRD.md` (`FR-01`–`FR-12`, `NFR-01`–`NFR-14`). | API contract change. | Every user and worker flow maps to explicit endpoints and errors. |
| 5. Security, Audio & Worker Internals | Detail auth/MFA, audit hash-chain, StruQ/upload hardening, cross-browser Web Audio, and fair scheduling. | Algorithms, invariants, browser fallbacks, engine adapter interface. | Secret literals or unverified upstream signatures presented as fact. | `PRD.md` (`NFR-01`–`NFR-14`). | Security review or browser matrix update. | Every security/audio/scheduling NFR has concrete realization logic. |
| 6. Requirement Realization & Delivery Slices | Map every `FR-*`/`NFR-*` to components, implementation surfaces, failure modes, and checkpoints. | Realization table, Component List, Slice Map. | Missing obligations or self-certified verdicts. | `PRD.md` + `TESTING.md`. | Requirement or scope revision. | 100% of `FR-01`–`FR-12` and `NFR-01`–`NFR-14` mapped. |
| 7. `DP-CLAIM` Verification Register | Track verified facts vs unverified upstream assumptions before coding. | Claim ID, classification, verification method, impact, gate trigger. | Treating unverified upstream APIs as confirmed. | Upstream repos/docs (to be verified pre-Checkpoint 2). | Upstream check completion. | All unverified upstream pins/APIs explicitly flagged and gated. |

---

## 1. Locked Visual Design System — Style 6 (`Modern Studio Craft`)

Style 6 fuses **HEARTH / STVDIO** warm-stone architectural calm (oatmeal-linen left rail, sunlit warm-stone canvas, crisp `14px` soft-white elevated cards), **Style 5's Swiss Grotesk + Monospace typography**, and **Style 1's hardware-inspired signal vermilion / petrol-slate / sage-mint functional accents** — with **zero Windows 95 bevels**, **zero chiseled 3D fader trenches**, and **zero purple/cobalt AI-slop accents**.

### 1.1 OKLCH Color & Surface Tokens (Light & Dark Parity)

All UI surfaces, controls, waveforms, and status pills consume CSS custom properties strictly from the locked Style 6 token sheet below:

| Token | Light Mode (`:root`, `color-scheme: light`) | Dark Mode (`data-theme="dark"`, `color-scheme: dark`) | Semantic Role |
|---|---|---|---|
| `--bg` | `oklch(0.955 0.006 85)` | `oklch(0.155 0.008 75)` | Primary warm-stone studio canvas |
| `--sidebar-bg` | `oklch(0.942 0.008 82)` | `oklch(0.138 0.008 75)` | Oatmeal-linen left navigation rail |
| `--nav-active` | `oklch(0.898 0.014 82)` | `oklch(0.242 0.012 76)` | Active left-rail navigation item fill |
| `--sand-tint` | `oklch(0.942 0.010 82)` | `oklch(0.238 0.011 76)` | Top-bar CU telemetry pill fill |
| `--surface` | `oklch(0.995 0.002 85)` | `oklch(0.205 0.009 75)` | Soft-white elevated cards, top bar, player bar (`14px` radius) |
| `--surface-2` | `oklch(0.922 0.008 85)` | `oklch(0.258 0.010 75)` | Recessed controls, segmented switch tracks, workspace pill |
| `--surface-hover` | `oklch(0.942 0.007 85)` | `oklch(0.240 0.010 75)` | Interactive row and control hover state |
| `--fg` | `oklch(0.185 0.008 70)` | `oklch(0.945 0.006 85)` | Primary carbon ink / crisp stone text |
| `--fg-muted` | `oklch(0.440 0.011 75)` | `oklch(0.750 0.010 80)` | Secondary labels, metadata, timestamps |
| `--accent` | `oklch(0.530 0.185 37)` | `oklch(0.530 0.185 37)` | Signal vermilion primary CTA, active nav icon, splice handle |
| `--accent-hover` | `oklch(0.480 0.180 36)` | `oklch(0.480 0.180 36)` | Primary vermilion CTA hover |
| `--accent-ink` | `oklch(0.455 0.172 35)` | `oklch(0.790 0.145 40)` | High-contrast vermilion text inside tinted pills |
| `--accent-tint` | `oklch(0.948 0.026 38)` | `oklch(0.275 0.042 36)` | Soft vermilion tint (`Shut Down GPU` pill, alerts) |
| `--accent-tint-border` | `oklch(0.840 0.060 38)` | `oklch(0.390 0.075 36)` | Soft vermilion pill border |
| `--accent-soft` | `oklch(0.690 0.125 38)` | `oklch(0.690 0.125 38)` | Secondary vermilion highlight / active slider fill |
| `--accent-window` | `oklch(0.530 0.185 37 / 0.13)` | `oklch(0.530 0.185 37 / 0.13)` | Studio `Replace Section` bracket window shading |
| `--accent-2` | `oklch(0.455 0.095 192)` | `oklch(0.690 0.105 192)` | Petrol-slate secondary signal (focus rings, A/B selection, Solo) |
| `--accent-2-tint` | `oklch(0.945 0.022 192)` | `oklch(0.265 0.030 192)` | Soft petrol-slate pill background |
| `--accent-2-border` | `oklch(0.820 0.045 192)` | `oklch(0.395 0.055 192)` | Soft petrol-slate pill border |
| `--on-accent` | `oklch(0.995 0.002 85)` | `oklch(0.995 0.002 85)` | Foreground text/icons on `--accent` |
| `--on-accent-2` | `oklch(0.995 0.002 85)` | `oklch(0.155 0.008 75)` | Foreground text/icons on `--accent-2` |
| `--border` | `oklch(0.855 0.008 85)` | `oklch(0.310 0.009 78)` | Hairline structural card & rail dividers (`1px`) |
| `--border-control` | `oklch(0.615 0.012 80)` | `oklch(0.490 0.012 78)` | Input & interactive button borders (WCAG >= 3:1 non-text) |
| `--track-bg` | `oklch(0.865 0.010 85)` | `oklch(0.330 0.010 78)` | Slim `4px` horizontal slider & scrubber tracks |
| `--ok` | `oklch(0.445 0.125 156)` | `oklch(0.765 0.135 156)` | Sage-mint ready text (`GPU Ready`, healthy checks) |
| `--ok-tint` | `oklch(0.945 0.028 156)` | `oklch(0.255 0.035 156)` | Soft sage-mint pill fill |
| `--ok-border` | `oklch(0.815 0.055 156)` | `oklch(0.390 0.068 156)` | Soft sage-mint pill border |
| `--ok-dot` | `oklch(0.585 0.158 156)` | `oklch(0.585 0.158 156)` | Live status indicator dot |
| `--warn` | `oklch(0.485 0.135 66)` | `oklch(0.485 0.135 66)` | Amber caution text (draining, quota > 80%) |
| `--warn-tint` | `oklch(0.952 0.036 78)` | `oklch(0.270 0.038 72)` | Amber caution pill background |
| `--focus-ring` | `oklch(0.455 0.095 192)` | `oklch(0.690 0.105 192)` | Visible `2px` keyboard focus ring (`outline-offset: 2px`) |
| `--wave-played` | `oklch(0.365 0.012 72)` | `oklch(0.780 0.010 82)` | Waveform bars behind playhead |
| `--wave-unplayed` | `oklch(0.755 0.012 82)` | `oklch(0.415 0.012 78)` | Waveform bars ahead of playhead |
| `--wave-axis` | `oklch(0.825 0.009 84)` | `oklch(0.310 0.009 78)` | Center waveform baseline |
| `--shadow-card` | `0 1px 2px oklch(0.20 0.008 75 / 0.04), 0 6px 20px oklch(0.20 0.008 75 / 0.045)` | `0 1px 2px oklch(0.05 0.005 75 / 0.28), 0 8px 24px oklch(0.05 0.005 75 / 0.34)` | Crisp subtle card elevation |
| `--shadow-pill` | `0 1px 3px oklch(0.20 0.008 75 / 0.09)` | `0 1px 3px oklch(0.05 0.005 75 / 0.45)` | Active segmented pill lift |
| `--shadow-thumb` | `0 1px 3px oklch(0.20 0.008 75 / 0.22)` | `0 1px 4px oklch(0.05 0.005 75 / 0.55)` | Slider thumb elevation |

### 1.2 Typography, Radii & WCAG 2.2 AA Standards
- **Display Font (`--font-display`):** `'Neue Haas Grotesk Display Pro', 'Helvetica Neue', 'Avenir Next', ui-sans-serif, sans-serif` (headings, wordmark, workspace titles).
- **Body Font (`--font-body`):** `'Avenir Next', 'Helvetica Neue', -apple-system, BlinkMacSystemFont, sans-serif` (base `14px`, line-height `1.5`).
- **Monospace Font (`--font-mono`):** `'SF Mono', 'Menlo', 'IBM Plex Mono', ui-monospace, monospace` with `font-variant-numeric: tabular-nums` for BPM, durations, seeds, CU burn, and latency telemetry.
- **Geometry:** Left rail width `204px` (collapses to drawer on `< 960px`); top bar min-height `60px`; sticky bottom player `68px`; elevated cards `14px` border-radius; nav links/inputs `10px` radius; pills & segmented toggles `9999px`; stem faders are slim `4px` horizontal tracks with smooth circular thumbs.
- **WCAG 2.2 AA Contrast Floors:**
  - `--fg` on `--surface` and `--bg`: `>= 11.5:1` (Light & Dark).
  - `--fg-muted` on `--surface` and `--bg`: `>= 4.8:1` (Light & Dark).
  - `--on-accent` on `--accent`, `--accent-ink` on `--accent-tint`, `--ok` on `--ok-tint`: `>= 4.5:1`.
  - `--border-control` against `--surface`: `>= 3.0:1` non-text contrast; keyboard `:focus-visible` uses `2px solid var(--focus-ring)`.

### 1.3 Brand & Logo Assets — Concept B (`Harmonic Monolith`, Locked)
The production brand identity is locked to **Concept B — Harmonic Monolith** (4-stem asymmetric vertical sculpture: three neutral bars, signal vermilion hero bar 2, and a petrol-slate anchor dot above bar 4), incorporating both V2 visual refinements:
1. Frameless macOS/PWA Dock squircle icons (no nested inner rounded-square border; the four stem bars scale directly onto a unified matte warm-charcoal squircle `oklch(0.185 0.008 75)`).
2. Desaturated dark-mode anodized petrol-slate dot (`oklch(0.640 0.082 192)`) so the mineral accent remains restrained on dark surfaces.

Locked production assets:
- `frontend/public/brand/logo-mark.svg` — canonical `64×64` vector SVG using `currentColor` for neutral bars (`#181614` Light / `#F5F3EE` Dark), `#C84217` vermilion hero bar 2, and `#1E6B73` (Light) / `oklch(0.640 0.082 192)` (Dark) petrol-slate anchor dot; mounted in the rail header (`24×24`–`28×28` mark + uppercase `OPEN MUSIC` / `Studio` lockup) and login/MFA header.
- `frontend/public/brand/favicon.svg` — optically tuned `viewBox="0 0 44 44"` adaptive favicon with embedded `prefers-color-scheme: dark` `<style>` rules.
- `frontend/public/brand/icon-192.png` — `192×192` frameless Concept B PWA icon on matte warm-charcoal squircle.
- `frontend/public/brand/icon-512.png` — `512×512` frameless Concept B macOS Dock / PWA icon on matte warm-charcoal squircle.
- `frontend/public/brand/manifest.webmanifest` — standalone PWA manifest (`Open Music Studio`, `background_color: "#F5F3EF"`, `theme_color: "#181614"`, referencing `/brand/icon-192.png` and `/brand/icon-512.png`).

---

## 2. System Topology & Network Isolation (`NFR-07`, `NFR-11`)

```text
  [ Invited Studio Users (Chromium / Safari) ]
                       |
                       | WireGuard / Tailscale ACL:
                       | allow tag:studio-users -> tag:open-music-studio:443 ONLY
                       | (DENY host SSH, Syncthing, LAN, other tailnet nodes)
                       v
+------------------------------------------------------------------------------+
|  VPS (Docker Compose Stack — Single Host, Persistent Local Disk)             |
|                                                                              |
|  +-----------------------------+      +-----------------------------------+  |
|  | tailscale (sidecar)         |      | nginx (Dual-Listener Proxy)       |  |
|  | - TS_AUTHKEY (tagged)       |<---->| 1) Tailscale Interface (:443)     |  |
|  | - tag:open-music-studio     |      |    -> Studio UI, /api/*, /metrics |  |
|  | - network_mode shared w/    |      |                                   |  |
|  |   private nginx listener    |      | 2) Public HTTPS (:443, Let's Enc) |  |
|  +-----------------------------+      |    -> PUBLIC_WORKER_DOMAIN        |  |
|                                       |    -> ALLOW ONLY /api/worker/*    |  |
|                                       |    -> ALL OTHER PATHS -> 404      |  |
|                                       +-----------------+-----------------+  |
|                                                         |                    |
|                                       Internal Docker   | http://app:8000    |
|                                       Network (no host  v                    |
|                                       port exposure)  +-------------------+  |
|                                                       | app (FastAPI)     |  |
|  +----------------------------------------------------+ - Auth/MFA/CSRF   |  |
|  | Persistent Bind Mounts:                            | - SSE Broker      |  |
|  | - ./data/oms.db (SQLite WAL; or external Postgres) | - Fair Scheduler  |  |
|  | - ./storage/{seeds,tracks,stems,peaks,tmp}/        | - ffmpeg pipeline |  |
|  +----------------------------------------------------+ - Lease Reaper    |  |
|  | Persistent Bind Mounts:                            | - Housekeeping    |  |
|  | - ./data/oms.db (SQLite WAL; or external Postgres) | - Wake Coordinator|  |
|  | - ./storage/{seeds,tracks,stems,peaks,tmp}/        |   (none / colab / |  |
|  +----------------------------------------------------+    modal / hook)  |  |
|                                                       +-------------------+  |
+-------------------------------------------------------------------^----------+
                                                                    |
                                  Outbound HTTPS ONLY (TLS 1.3)     |
                                  Authorization: Bearer <TOKEN>     |
                                  POST /api/worker/poll (20s LP)    |
                                  POST /api/worker/heartbeat (15s)  |
                                  PUT  /api/worker/jobs/{id}/art... |
                                                                    |
+------------------------------------------------------------------------------+
|  Stateless GPU Worker (4 Interchangeable Modes)                              |
|  1) Headless Colab Auto-Wake (`SERVERLESS_PROVIDER=colab`): VPS provisions   |
|     & deletes runtime via `colaboratory.googleapis.com/v1beta`, uploads      |
|     bundled `/app/worker/oms_worker.py`, optional single-file Drive archive. |
|  2) Manual Colab Notebook (`worker/colab_worker.ipynb`)                      |
|  3) Local NVIDIA CUDA GPU (`oms_worker.py --engine gpu`, local SSD cache)    |
|  4) Serverless Modal / Webhook (`worker/modal_worker.py`, Volumes + HMAC)    |
|  - Pinned ACE-Step 1.5 (text2music / cover / repaint / extend)               |
|  - Pinned Demucs (htdemucs 4-stem separation)                                |
|  - CU Guard: idle >= DEFAULT_IDLE_SHUTDOWN_MINUTES OR shutdown/force-stop    |
|              -> google.colab.runtime.unassign() / DELETE /v1beta/runtimes/*  |
+------------------------------------------------------------------------------+
```

### 2.1 Storage Layout on VPS Disk (`STORAGE_ROOT`)
All media files are stored under UUIDv4 filenames inside non-executable directories with `0750` directory / `0640` file permissions:
- `storage/seeds/{user_uuid}/{seed_uuid}.wav` (48 kHz normalized PCM WAV, metadata stripped)
- `storage/tracks/{user_uuid}/{track_uuid}.wav` (master WAV) and `{track_uuid}.mp3` (optional 320 kbps download/stream derivative)
- `storage/stems/{user_uuid}/{track_uuid}/{vocals|drums|bass|other}.wav`
- `storage/peaks/{user_uuid}/{asset_uuid}.peaks.json` (`~4 KB` precomputed stereo min/max bins)
- `storage/tmp/{job_uuid}/` (ephemeral upload staging, cleaned atomically or by 24 h housekeeping)

---

## 3. Database Schema (SQLAlchemy 2.0 + Alembic)

The ORM uses portable SQLAlchemy 2.0 column types (`String(36)` UUID keys, UTC `DateTime(timezone=True)`, `JSON` columns, explicit `ForeignKey(..., ondelete=...)` constraints) so the exact migration chain runs cleanly on both **SQLite WAL** (default) and **PostgreSQL** (`DATABASE_URL`).

| Table | Primary Key & Unique Constraints | Key Columns | Indexes & Ownership |
|---|---|---|---|
| `users` | `id` (UUID), `UNIQUE(email)` | `email`, `display_name`, `password_hash` (Argon2id), `role` (`admin` \| `user`), `is_active`, `mfa_required` (default `true`), `mfa_enrolled_at`, `failed_login_count`, `locked_until`, `created_at`, `updated_at` | `idx_users_email` |
| `user_mfa` | `user_id` (FK → `users.id`) | `totp_secret_enc` (Fernet-encrypted using key derived from `SESSION_SECRET`), `verified_at`, `last_used_step` (replay prevention for RFC 6238 TOTP), `updated_at` | 1:1 with `users` |
| `mfa_recovery_codes` | `id` (UUID) | `user_id` (FK → `users.id`), `code_hash`, `used_at` (nullable), `created_at` | `idx_mfa_recovery_user` |
| `sessions` | `id` (UUID), `UNIQUE(token_hash)` | `user_id` (FK → `users.id`), `token_hash` (SHA-256), `csrf_token_hash`, `mfa_verified` (bool), `ip_address`, `user_agent`, `expires_at`, `revoked_at`, `created_at` | `idx_sessions_user`, `idx_sessions_expires` |
| `workspaces` | `id` (UUID) | `owner_user_id` (FK → `users.id`), `name`, `description`, `is_default`, `created_at`, `updated_at` | `idx_workspaces_owner` |
| `composer_drafts` | `id` (UUID), `UNIQUE(owner_user_id, workspace_id)` | `owner_user_id`, `workspace_id`, `mode` (`simple` \| `custom`), `payload_json` (prompt, lyrics, style, exclude, bpm, duration, seed, batch_size, seed_id), `updated_at` | `idx_drafts_owner_ws` |
| `audio_seeds` | `id` (UUID) | `owner_user_id`, `workspace_id` (nullable), `title`, `source_type` (`upload` \| `mic_recording`), `original_mime`, `storage_rel_path`, `peaks_rel_path`, `duration_sec`, `size_bytes`, `sha256`, `persona_metadata_json` (Phase 3 ready), `created_at` | `idx_seeds_owner_created` |
| `tracks` | `id` (UUID) | `owner_user_id`, `workspace_id`, `job_id` (FK → `jobs.id`), `parent_track_id` (nullable self-FK), `parent_seed_id` (nullable FK → `audio_seeds.id`), `operation` (`text2music` \| `cover` \| `repaint` \| `extend`), `status` (`ready` \| `candidate` \| `discarded` \| `deleted`), `title`, `lyrics`, `style_prompt`, `exclude_style`, `bpm`, `duration_sec`, `seed_value`, `engine_id`, `edit_region_json` (`start_sec`, `end_sec`, `extend_from_sec`), `audio_wav_path`, `audio_mp3_path`, `peaks_rel_path`, `size_bytes`, `is_starred`, `stem_mix_state_json`, `created_at`, `updated_at` | `idx_tracks_owner_ws_created`, `idx_tracks_parent`, `idx_tracks_starred` |
| `track_stems` | `id` (UUID), `UNIQUE(track_id, stem_name)` | `track_id` (FK → `tracks.id`), `owner_user_id`, `stem_name` (`vocals` \| `drums` \| `bass` \| `other`), `storage_rel_path`, `peaks_rel_path`, `size_bytes`, `last_accessed_at`, `created_at` | `idx_stems_track`, `idx_stems_last_accessed` |
| `batch_jobs` | `id` (UUID) | `owner_user_id`, `workspace_id`, `name`, `source_format` (`inline` \| `json` \| `csv`), `status` (`queued` \| `running` \| `paused` \| `completed` \| `cancelled` \| `partial_failed`), `total_items`, `completed_items`, `failed_items`, `auto_shutdown_gpu` (bool), `created_at`, `updated_at` | `idx_batches_owner_created` |
| `jobs` | `id` (UUID) | `owner_user_id`, `workspace_id`, `batch_job_id` (nullable FK), `job_type` (`text2music` \| `cover` \| `repaint` \| `extend` \| `stem_split`), `engine_id`, `status` (`queued` \| `claimed` \| `running` \| `completed` \| `failed` \| `cancelled`), `priority`, `payload_json`, `attempt_count`, `max_attempts` (default `3`), `worker_id`, `lease_expires_at`, `error_code`, `error_message`, `queue_wait_ms`, `gpu_infer_ms`, `upload_ms`, `total_ms`, `estimated_cu`, `created_at`, `claimed_at`, `completed_at` | `idx_jobs_status_created`, `idx_jobs_owner_created`, `idx_jobs_lease`, `idx_jobs_batch` |
| `worker_heartbeats` | `worker_id` (PK string) | `gpu_model`, `status` (`online` \| `busy` \| `draining` \| `offline`), `active_job_id`, `vram_used_mb`, `vram_total_mb`, `uptime_sec`, `idle_sec`, `idle_shutdown_minutes`, `estimated_cu_session`, `shutdown_requested_at`, `shutdown_requested_by`, `last_seen_at` | `idx_workers_last_seen` |
| `usage_quotas` | `user_id` (PK FK → `users.id`) | `daily_job_limit`, `monthly_job_limit`, `max_batch_size`, `monthly_cu_budget`, `monthly_gpu_minutes_budget`, `storage_quota_mb`, `can_use_covers`, `can_use_stems`, `can_use_batch`, `updated_by`, `updated_at` | 1:1 with `users` |
| `audit_events` | `seq_id` (BIGINT auto-increment PK) | `event_id` (UUID), `timestamp_utc`, `actor_user_id` (nullable), `action`, `target_type`, `target_id`, `ip_address`, `correlation_id`, `metadata_json`, `prev_hash`, `entry_hash` | Append-only; `idx_audit_ts`, `idx_audit_action` |
| `retention_policies` | `policy_key` (PK string) | `enabled` (bool), `retention_value` (int), `retention_unit` (`hours` \| `days`), `last_run_at`, `last_reclaimed_bytes`, `updated_by`, `updated_at` | Seeded with 4 default policies (`NFR-06`) |

### 3.1 SQLite WAL & PostgreSQL Parity Rules
- On SQLite engine connect: execute `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`.
- On job claiming:
  - **PostgreSQL:** Single transactional `SELECT ... FROM jobs WHERE ... ORDER BY ... FOR UPDATE SKIP LOCKED LIMIT 1`.
  - **SQLite:** `BEGIN IMMEDIATE` transaction performing the identical fair-selection query + atomic `UPDATE jobs SET status='claimed', worker_id=?, lease_expires_at=? WHERE id=? AND status='queued'`.

---

## 4. API, SSE & Worker Protocol Contracts

All browser state-mutating endpoints (`POST`, `PUT`, `PATCH`, `DELETE`) require an authenticated, MFA-verified session cookie (`oms_session`) AND matching `X-CSRF-Token` header (except `/api/auth/login` which establishes the pre-MFA session, and `/api/auth/mfa/*` which validates the pre-MFA session + CSRF token).

### 4.1 Authentication, MFA & Session Endpoints
| Method & Path | Access | Purpose & Key Failure Responses |
|---|---|---|
| `POST /api/auth/login` | Public (Tailscale) | Verify email + Argon2id password. Rate-limited (5/15m). Sets `oms_session` with `mfa_verified=false` and returns `{mfa_enrolled, csrf_token}`. `401` on invalid credentials, `429` on lockout. |
| `POST /api/auth/mfa/enroll` | Pre-MFA session | Generates TOTP secret (encrypted at rest), returns `otpauth://` URI + QR SVG data. `409` if already enrolled. |
| `POST /api/auth/mfa/verify` | Pre-MFA session | Validates 6-digit RFC 6238 TOTP code (skew `±1` step, replay-protected via `last_used_step`). Upgrades session to `mfa_verified=true`; on initial enrollment returns 10 single-use recovery codes once. |
| `POST /api/auth/mfa/recovery` | Pre-MFA session | Consumes one hashed recovery code, upgrades session, appends `audit_events`, and warns user to regenerate codes if `< 3` remain. |
| `POST /api/auth/logout` | Any session | Revokes current session row and clears cookie. |
| `GET /api/auth/me` | MFA-verified | Returns current user profile, role, active quotas, and feature flags. |

### 4.2 Studio, Composer, Tracks, Seeds, Stems & SSE Endpoints
| Method & Path | Purpose & Contract |
|---|---|
| `GET/POST/PATCH /api/workspaces` | List/create/rename workspaces scoped to `current_user.id`. |
| `GET/PUT /api/drafts/{workspace_id}` | Fetch or debounced-upsert Composer draft (`FR-11`). |
| `POST /api/jobs/generate` | Enqueue `1..max_batch_size` jobs (`Simple` or `Custom`, optional `parent_seed_id` for `cover`). Enforces quotas & feature flags; returns `202` with `batch_job_id` + `job_ids`. |
| `GET /api/jobs` / `POST /api/jobs/{id}/cancel` | List user's jobs with split phase timings; cancel queued job. |
| `GET /api/tracks` | Search & filter user tracks (`workspace_id`, `q`, `starred`, `operation`, `has_stems`, pagination). |
| `GET/PATCH/DELETE /api/tracks/{id}` | Track metadata + lineage tree, edit title/star/mix-state (`stem_mix_state_json`), soft/hard delete. |
| `GET /api/tracks/{id}/audio` | RFC 9110 `206 Partial Content` streaming (`Accept-Ranges: bytes`, `Range`, `Content-Range`, `ETag`). |
| `GET /api/tracks/{id}/peaks` | Returns precomputed `~4 KB` stereo waveform peak JSON (`Cache-Control: private, max-age=86400`). |
| `POST /api/tracks/{id}/repaint` | Enqueue Studio `Replace Section` job (`start_sec`, `end_sec`, edited lyrics/style) creating a `candidate` child track. |
| `POST /api/tracks/{id}/commit-candidate` | Promotes candidate track to `ready` (or `/discard-candidate` marks `discarded`). |
| `POST /api/tracks/{id}/extend` | Enqueue `extend` job from `extend_from_sec` creating immutable child track. |
| `POST /api/tracks/{id}/stems` | Enqueue Demucs 4-stem split (`409` if already split unless `force=true`). |
| `GET /api/tracks/{id}/stems/{stem}` | `206 Range` audio stream for `vocals`, `drums`, `bass`, or `other`. |
| `GET /api/tracks/{id}/stems/export.zip` | Streams verified ZIP archive of all 4 WAV stems. |
| `GET/POST/DELETE /api/seeds` | Upload `.wav`/`.mp3`/`.m4a`/`.flac` or mic recording (`multipart/form-data`, `<= 50 MB`, `<= 480 s`), inspect magic bytes, normalize via `ffmpeg` to 48 kHz WAV, compute peaks. |
| `GET /api/events/stream` | Authenticated SSE stream pushing per-user job state changes, batch progress, and worker GPU/CU heartbeat snapshots. |

### 4.3 Batch Queue, Stats, Wiki & Admin Endpoints
| Method & Path | Purpose & Contract |
|---|---|
| `GET/POST /api/batches` | List user batches; submit bulk JSON/CSV batch (atomic row validation before enqueue). |
| `POST /api/batches/{id}/{pause\|resume\|cancel-remaining}` | Control remaining queued jobs in a batch without disturbing completed tracks. |
| `GET /api/stats/me` / `GET /api/stats/global` | User usage & CU/disk metrics (`/global` requires `admin` and includes `p50`/`p95` latencies). |
| `GET /api/wiki` / `GET /api/wiki/{slug}` | Serves sanitized Markdown/HTML for `user-guide`, `ops-deployment`, `security-and-mfa`. |
| `POST /api/worker-control/shutdown` | Admin-only (`require_admin`) graceful **Drain & Shut Down GPU** trigger (`FR-09`); optional `?force=true` hard-stops Headless Colab (`DELETE /v1beta/runtimes/{id}`). |
| `GET/POST/PATCH /api/admin/users/*` | Admin user lifecycle, disable (revokes sessions), MFA reset, quota & feature flag updates. |
| `GET /api/admin/audit` / `GET /api/admin/audit/export` / `POST /api/admin/audit/verify` | Filtered audit log query, JSONL/CSV export, and full hash-chain integrity check. |
| `GET/PUT /api/admin/retention-policies` | Configure scheduled housekeeping retention windows. |
| `POST /api/admin/housekeeping/dry-run` | Returns exact deletion candidates, counts, bytes to reclaim, and 10-minute signed `dry_run_token`. |
| `POST /api/admin/housekeeping/execute` | Requires valid matching `dry_run_token`; deletes matched files/rows and logs audit event. |
| `GET /healthz` / `GET /readyz` / `GET /metrics` | Liveness, DB+disk readiness, and private Prometheus metrics. |

### 4.4 Hardened Public Worker Protocol (`/api/worker/*` — Public Nginx Allowlist Only)
Every route requires `Authorization: Bearer <WORKER_BEARER_TOKEN>` compared via `hmac.compare_digest` (constant time), TLS 1.3 via Nginx, and strict request size caps (`<= 150 MB` for WAV artifact upload):

- `POST /api/worker/heartbeat` — Reports `worker_id`, `gpu_model`, `vram_used_mb`, `vram_total_mb`, `uptime_sec`, `idle_sec`, `active_job_id`, `estimated_cu_session`; extends active job lease; returns `{command: "continue" | "drain" | "shutdown", idle_shutdown_minutes}`.
- `POST /api/worker/poll` — Long-polls up to `WORKER_LONG_POLL_SECONDS` (`20 s`); if draining/shutdown returns `{command}` immediately; otherwise claims next fair-scheduled job and returns `{job_id, job_type, engine_id, payload, input_urls, lease_seconds}` or `204 No Content`.
- `GET /api/worker/inputs/{job_id}/{kind}` — Scoped, lease-verified audio download for `cover`/`repaint`/`extend`/`stem_split` source audio (only readable by the worker currently holding the active lease for `job_id`).
- `POST /api/worker/jobs/{job_id}/progress` — Updates progress percentage and phase marker (`gpu_infer_started`, `uploading`), refreshing lease.
- `PUT /api/worker/jobs/{job_id}/artifact/{kind}` — Streams produced WAV/stem artifact to `storage/tmp/{job_id}/`, validates audio integrity via `ffprobe`/`ffmpeg`, generates peak JSON and MP3 derivative, and commits atomically via `os.replace`.
- `POST /api/worker/jobs/{job_id}/complete` — Finalizes job with `gpu_infer_ms`, `upload_ms`, `estimated_cu`, and output metadata; broadcasts SSE event.
- `POST /api/worker/jobs/{job_id}/fail` — Records structured `error_code`/`error_message`; re-queues if retryable and `attempt_count < max_attempts`, else marks `failed`.

---

## 5. Security, Audio & Worker Implementation Specs

### 5.1 Prompt Injection & Upload Hardening (`NFR-04`)
1. **StruQ Structured Input Framing:** When dispatching `Simple` or `Custom` text to ACE-Step 1.5's built-in Qwen LM planner, user fields are serialized inside a strict JSON data schema (`{"task":"plan_song","user_prompt":...,"style_tags":...,"exclude_tags":...}`) separated from fixed system prompt instructions. No raw prompt concatenation or dynamic code execution occurs.
2. **Zero Unsafe Execution:** Subprocess calls (`ffmpeg`, `ffprobe`) strictly use `asyncio.create_subprocess_exec(*argv)` with hardcoded executable paths and `shell=False`.
3. **Upload Defense-in-Depth:**
   - Reject `Content-Length > 50 MB` at Nginx and FastAPI streaming layer.
   - Read header bytes and verify magic signature (`RIFF....WAVE`, `ID3`/MPEG frame sync, `ftyp` MP4/M4A, `fLaC`, `1A 45 DF A3` EBML/WebM).
   - Probe duration via `ffprobe`; reject if `<= 0 s` or `> 480 s` or if video streams are present (audio stream only).
   - Re-encode via `ffmpeg -y -i <tmp> -vn -map_metadata -1 -ar 48000 -ac 2 -c:a pcm_s16le <dest_uuid.wav>` to strip all container metadata, cover art, and polyglot payloads.

### 5.2 Tamper-Evident Audit Hash Chain (`NFR-02`)
```text
canonical_payload = JSON_canonical({
  seq_id, timestamp_utc, actor_user_id, action,
  target_type, target_id, ip_address, correlation_id, metadata_json
})
entry_hash = SHA256(prev_hash + "|" + canonical_payload)
```
- `seq_id = 1` uses `prev_hash = "GENESIS"`.
- A dedicated serializer lock (SQLite `BEGIN IMMEDIATE` / PostgreSQL advisory lock) ensures strict monotonic `seq_id` chaining.
- Metadata sanitizer strips any key matching `(?i)(password|secret|token|cookie|totp|recovery|authorization)` before serialization.

### 5.3 Cross-Browser Audio & Hardware Compatibility (`NFR-09`, `NFR-10`)
- **Recording Matrix:**
  1. Probe `MediaRecorder.isTypeSupported(...)` in priority order: `audio/webm;codecs=opus` → `audio/webm` → `audio/mp4;codecs=mp4a.40.2` → `audio/mp4`.
  2. Attach `MediaStreamAudioSourceNode` → `AnalyserNode` for real-time RMS level metering.
- **Safari AudioContext Unlock:** Instantiate/resume `AudioContext` strictly inside the user's `click`/`pointerdown` gesture handler (Play, Record, or Studio Mix enable).
- **Synchronized 4-Stem Mixer:** Fetch all 4 stems into `AudioBuffer` (or synchronized `MediaElementAudioSourceNode` fallback for large files), schedule `AudioBufferSourceNode.start(ctx.currentTime + 0.05, offsetSec)` on the same audio clock, route each stem through individual `GainNode` controlled by Mute/Solo/Volume logic (`effectiveGain = isMuted || (anySolo && !isSolo) ? 0 : volume`).
- **Output Device Switching:** Check `'setSinkId' in HTMLMediaElement.prototype`. When available (Chromium), expose the `audiooutput` selector from `enumerateDevices()` and apply `audioEl.setSinkId(deviceId)`. When unavailable (Safari), display a non-blocking tooltip: `"Output device is managed by macOS/iOS System Sound Settings"`. Subscribe to `navigator.mediaDevices.addEventListener('devicechange', refreshDevices)`.

### 5.4 Fair Round-Robin Job Scheduler, Lease Reaper & Engine Contract (`NFR-14`, `FR-09`, `FR-11`)
- **Per-User Fairness:** Maintain an in-memory/DB `last_claimed_user_order` cursor. When selecting the next `queued` job, group eligible queued jobs by `owner_user_id` (excluding paused batches and users over quota), pick the user who waited longest since their last claim (or lowest recent active share), and claim their oldest queued job.
- **Lease Reaper Background Task (every `15 s`):** Queries `jobs WHERE status IN ('claimed', 'running') AND lease_expires_at < NOW()`. Increments `attempt_count`; if `attempt_count < max_attempts`, resets `status='queued'`, clears `worker_id`, and emits SSE notification; otherwise marks `status='failed'` with `error_code='WORKER_LEASE_EXPIRED'`.
- **Swappable Engine Contract:**
  ```python
  class EngineAdapter(Protocol):
      engine_id: str
      def load_models(self, cache_dir: Path) -> None: ...
      def run_job(self, job_type: str, payload: dict, input_paths: dict[str, Path], output_dir: Path) -> JobArtifactResult: ...
  ```
  v1 ships `AceStep15Adapter` (`engine_id = "ace-step-1.5"`) and `DemucsHtdemucsAdapter` (`engine_id = "demucs-htdemucs"`). Phase 3 adds `Yue23BAdapter` and `AppleSiliconMlxAdapter` with zero VPS API or schema changes.

---

## 6. Requirement-to-Design Realization Mapping (`DP-DESIGN`)

### 6.1 Obligation Realization Matrix

| Req ID | Responsible Component(s) | Concrete Implementation Surface | Key Failure Handling | Verification Ref (`TESTING.md`) |
|---|---|---|---|---|
| `FR-01` | `CMP-4` (Frontend Shell) | `frontend/src/components/AppShell.tsx`, `TopBar.tsx`, `PlayerBar.tsx`, `theme.css` | Non-admin `/admin` route redirects & API returns `403` | `L2-FE-01`, `L4-E2E-01` |
| `FR-02` | `CMP-2`, `CMP-4` | `backend/app/routers/jobs.py`, `frontend/src/views/CreateView.tsx` | Bounds/batch cap violations return `422`/`429` | `L1-API-02`, `L4-E2E-02` |
| `FR-03` | `CMP-2`, `CMP-4` | `backend/app/services/sse_broker.py`, `frontend/src/components/InspectorDrawer.tsx` | SSE auto-reconnect with `Last-Event-ID`; strict `user_id` topic filter | `L3-INT-03`, `L4-E2E-02` |
| `FR-04` | `CMP-2`, `CMP-4`, `CMP-5` | `backend/app/routers/seeds.py`, `backend/app/services/media.py`, `MicRecorder.tsx` | Invalid MIME/`>50MB`/`>480s` rejected `413`/`422`; `ffmpeg` error cleans temp file | `L3-INT-02`, `L4-E2E-03` |
| `FR-05` | `CMP-2`, `CMP-4`, `CMP-5` | `backend/app/routers/tracks.py`, `frontend/src/views/StudioView.tsx`, `WaveformEditor.tsx` | Region `<2s` or out-of-range rejected `422`; discard leaves original immutable | `L2-FE-03`, `L4-E2E-04` |
| `FR-06` | `CMP-2`, `CMP-4`, `CMP-5` | `backend/oms/routers/tracks.py` (`POST /extend`), `worker/oms_worker.py` (`AceStep15Engine`) | Invalid timestamp returns `422`; parent track untouched | `L3-INT-04`, `L4-E2E-04` |
| `FR-07` | `CMP-2`, `CMP-4`, `CMP-5` | `backend/oms/routers/tracks.py` (`stems`), `frontend/src/audio/StemMixerEngine.ts`, `worker/oms_worker.py` (`DemucsEngine`) | Duplicate split returns `409`; missing stem file returns `404` cleanly | `L2-FE-04`, `L3-INT-04`, `L4-E2E-04` |
| `FR-08` | `CMP-2`, `CMP-4` | `backend/oms/routers/workspaces.py`, `LibraryView.tsx`, `SeedsVoicesView.tsx` | Deleting seed in active queued job returns `409` with active job reference | `L3-INT-01`, `L4-E2E-05` |
| `FR-09` | `CMP-3`, `CMP-5` | `backend/oms/routers/worker.py`, `worker/oms_worker.py` (`maybe_unassign_colab`), `worker/colab_worker.ipynb` | Heartbeat silence `>45s` flips status to `offline`; drain completes active upload | `L3-INT-05`, `L4-E2E-06`, `L5-COLAB-04` |
| `FR-10` | `CMP-2`, `CMP-3`, `CMP-4` | `backend/app/routers/batches.py`, `frontend/src/components/BatchImportModal.tsx` | Any bad CSV/JSON row aborts whole import with row-indexed `422` | `L1-API-03`, `L3-INT-05`, `L4-E2E-05` |
| `FR-11` | `CMP-2`, `CMP-3`, `CMP-4` | `backend/app/routers/drafts.py`, `backend/app/services/lease_reaper.py`, `useDraftAutosave.ts` | Lease expiry requeues up to `3` attempts; localStorage reconciles on reconnect | `L3-INT-05`, `L4-E2E-02` |
| `FR-12` | `CMP-2`, `CMP-4` | `backend/app/routers/wiki.py`, `frontend/src/views/WikiView.tsx`, `docs/wiki/*.md` | Strict HTML sanitization strips `<script>` / event handlers | `L1-SEC-02`, `L4-E2E-07` |
| `NFR-01` | `CMP-1` | `backend/app/services/auth.py`, `mfa.py`, `csrf.py`, `rate_limit.py` | Lockout `429`; pre-MFA blocked `403`; cross-user ID probe returns `404` | `L1-SEC-01`, `L3-INT-01`, `L4-E2E-01` |
| `NFR-02` | `CMP-1` | `backend/app/services/audit.py`, `backend/app/routers/admin_audit.py` | Secret-key scrubber + hash-chain verifier flags any tampered row | `L1-SEC-03`, `L3-INT-01` |
| `NFR-03` | `CMP-2`, `CMP-4` | `backend/app/routers/stats.py`, `frontend/src/views/StatsView.tsx` | Non-admin blocked from `/api/stats/global` (`403`) | `L3-INT-01`, `L4-E2E-06` |
| `NFR-04` | `CMP-1`, `CMP-2`, `CMP-5` | `backend/oms/audio.py`, `backend/oms/security.py`, `worker/oms_worker.py` (`extract_struq_fields`), Option C PI gate | Reject spoofed magic bytes, polyglots, oversized uploads, unframed prompts; zero `shell=True` | `L1-SEC-02`, `L3-INT-02`, `SEC-PI-GATE` |
| `NFR-05` | `CMP-1`, `CMP-2`, `CMP-4` | `backend/oms/routers/admin.py`, `backend/oms/auth.py`, `AdminView.tsx` | Disabled user sessions revoked immediately; quota exceed returns `429` | `L1-API-03`, `L4-E2E-06` |
| `NFR-06` | `CMP-3`, `CMP-4` | `backend/oms/housekeeping.py`, `backend/oms/routers/admin.py` | Missing/expired/mismatched `dry_run_token` rejects delete with `400`/`409` | `L3-INT-06`, `L4-E2E-06` |
| `NFR-07` | `CMP-6` | `Dockerfile`, `docker-compose.yml`, `docker-compose.dev.yml`, `infra/nginx/nginx.conf`, `infra/tailscale/acl-template.json` | Public Nginx (`:8443` <- `:443`) returns `404` on any non-`/api/worker/*` route | `L3-INFRA-01` |
| `NFR-08` | `CMP-1`, `CMP-2`, `CMP-3` | `backend/app/db.py`, `services/storage.py`, `services/lease_reaper.py` | Atomic `tmp + fsync + replace` prevents partial track corruption | `L3-INT-02`, `L3-INT-05` |
| `NFR-09` | `CMP-4`, `CMP-2` | `frontend/src/audio/DeviceManager.ts`, `backend/app/services/media.py` | Missing `setSinkId` falls back cleanly to OS-default label | `L2-FE-04`, `L4-E2E-03` |
| `NFR-10` | `CMP-2`, `CMP-4` | `backend/app/services/range_stream.py`, `frontend/src/audio/RecorderMatrix.ts` | Invalid `Range` header returns `416`; Safari WebKit verified in CI | `L3-INT-02`, `L4-WEBKIT` |
| `NFR-11` | `CMP-6`, `CMP-7` | `.env.example`, `.gitignore`, `Dockerfile`, `docker-compose*.yml`, `infra/*`, `.github/workflows/ci.yml`, `docs/wiki/*` | Secret/PII regex scan returns zero matches across repo | `L1-HYGIENE-01` |
| `NFR-12` | `CMP-1`, `CMP-3` | `backend/app/observability/logging.py`, `metrics.py`, `asof_hook.py` | Unset `ASOF_SPOOL_DIR` stays no-op; `/metrics` blocked on public listener | `L3-INT-06`, `L3-INFRA-01` |
| `NFR-13` | `CMP-2`, `CMP-3` | `backend/app/services/peaks.py`, `range_stream.py`, `routers/worker.py` | Peak generation failsafe logs error and retries; timing fields recorded on every job | `L3-PERF-01` |
| `NFR-14` | `CMP-3` | `backend/app/services/scheduler.py` | Heavy batch user cannot starve interactive user in multi-user queue test | `L3-INT-05` |

### 6.2 Component List & Delivery Slice Map (Independent Build Plan)

```yaml
components:
  - id: CMP-1
    type: module
    paths:
      - backend/app/db.py
      - backend/app/models/
      - backend/alembic/
      - backend/app/services/auth.py
      - backend/app/services/mfa.py
      - backend/app/services/audit.py
      - backend/app/services/quotas.py
    inputs:
      - env:DATABASE_URL
      - env:SESSION_SECRET
    outputs:
      - db:oms_schema
      - log:audit_events
    requirement_ids: [NFR-01, NFR-02, NFR-05, NFR-08, NFR-12]

  - id: CMP-2
    type: module
    paths:
      - backend/app/routers/workspaces.py
      - backend/app/routers/drafts.py
      - backend/app/routers/jobs.py
      - backend/app/routers/tracks.py
      - backend/app/routers/stems.py
      - backend/app/routers/seeds.py
      - backend/app/routers/batches.py
      - backend/app/routers/stats.py
      - backend/app/routers/wiki.py
      - backend/app/services/media.py
      - backend/app/services/peaks.py
      - backend/app/services/range_stream.py
      - backend/app/services/sse_broker.py
    inputs:
      - http:studio_api
      - file:storage_root
    outputs:
      - http:sse_events
      - file:normalized_wav_and_peaks
    requirement_ids: [FR-02, FR-03, FR-04, FR-05, FR-06, FR-07, FR-08, FR-10, FR-11, FR-12, NFR-03, NFR-04, NFR-08, NFR-10, NFR-13]

  - id: CMP-3
    type: module
    paths:
      - backend/app/routers/worker.py
      - backend/app/services/scheduler.py
      - backend/app/services/lease_reaper.py
      - backend/app/services/housekeeping.py
      - backend/app/observability/metrics.py
      - backend/app/observability/asof_hook.py
    inputs:
      - http:worker_api
      - env:WORKER_BEARER_TOKEN
    outputs:
      - db:job_state_transitions
      - http:prometheus_metrics
    requirement_ids: [FR-09, FR-10, FR-11, NFR-06, NFR-08, NFR-12, NFR-13, NFR-14]

  - id: CMP-4
    type: module
    paths:
      - frontend/src/styles/tokens.css
      - frontend/src/components/AppShell.tsx
      - frontend/src/views/CreateView.tsx
      - frontend/src/views/StudioView.tsx
      - frontend/src/views/LibraryView.tsx
      - frontend/src/views/SeedsVoicesView.tsx
      - frontend/src/views/StatsView.tsx
      - frontend/src/views/AdminView.tsx
      - frontend/src/views/WikiView.tsx
      - frontend/src/audio/StemMixerEngine.ts
      - frontend/src/audio/DeviceManager.ts
    inputs:
      - http:studio_api
      - http:sse_events
    outputs:
      - ui:modern_studio_craft_spa
    requirement_ids: [FR-01, FR-02, FR-03, FR-04, FR-05, FR-06, FR-07, FR-08, FR-09, FR-10, FR-11, FR-12, NFR-03, NFR-05, NFR-06, NFR-09, NFR-10]

  - id: CMP-5
    type: script
    paths:
      - worker/oms_worker.py
      - worker/pyproject.toml
      - worker/colab_worker.ipynb
      - worker/tests/test_worker.py
      - worker/tests/test_real_wire_fastapi_integration.py
    inputs:
      - http:worker_api
      - dir:google_drive_model_cache
    outputs:
      - http:worker_artifacts
      - http:worker_heartbeats
    requirement_ids: [FR-04, FR-05, FR-06, FR-07, FR-09, NFR-04]

  - id: CMP-6
    type: config
    paths:
      - Dockerfile
      - docker-compose.yml
      - docker-compose.dev.yml
      - infra/nginx/nginx.conf
      - infra/tailscale/acl-template.json
      - .github/workflows/ci.yml
    inputs:
      - file:.env
    outputs:
      - runtime:docker_stack
    requirement_ids: [NFR-07, NFR-11, NFR-12]
```

**Checkpoint Delivery Slices:**
- **Checkpoint 1 (Current):** Repo init, `.gitignore`, `.env.example`, `docs/PRD.md`, `docs/DESIGN.md`, `docs/wiki/*.md`, `TESTING.md`.
- **Checkpoint 1b (Visual Brand Pass):** Matching Light + Dark Logo assets (`oms-logo-light.svg`, `oms-logo-dark.svg`).
- **Checkpoint 2 (Backend Core & Worker Verification):** Resolve all `DP-CLAIM` upstream pins first; build `CMP-1`, `CMP-2`, `CMP-3`, `CMP-5` (mock + real adapter harness), `CMP-6`.
- **Checkpoint 3 (Frontend Style 6 Studio SPA):** Build `CMP-4` with all 7 views, Style 6 tokens, Web Audio 4-stem mixer, mic/output device handling, Safari compatibility.
- **Checkpoint 4 (Verification, Security & Public Release):** Execute `/test-orchestrate` (L1–L4 Chromium + WebKit), Option C PI gate + `security-review-agent`, live Colab Ultra L4 smoke test, and `/readme-craft` for GitHub `README.md`.

---

## 7. `DP-CLAIM` Verification Register

Per Development Discipline (`DP-CLAIM`), this register tracks verified upstream APIs, remaining runtime assumptions, and explicit verification gates across checkpoints.

| Claim ID | Claim / Assumption | Classification | Impact if Wrong | Required Verification Method & Evidence | Status |
|---|---|---|---|---|---|
| `CLAIM-01` | Upstream repository, Python package layout, and immutable commit pin for **ACE-Step 1.5**: `https://github.com/ACE-Music/ACE-Step-1.5` pinned to verified 40-char commit SHA `2e59c9d00d62c86ddb3d3b779203a20663f001f7` (`AceStepHandler` in `acestep.handler`, `LLMHandler` in `acestep.llm_inference`, `generate_music` / `GenerationParams` / `GenerationConfig` in `acestep.inference`). | `VERIFIED PIN / RUNTIME SMOKE PENDING` | Colab rebuild drift prevented by fail-closed `^[0-9a-f]{40}$` commit SHA enforcement in `worker/colab_worker.ipynb`. | Commit SHA `2e59c9d00d62c86ddb3d3b779203a20663f001f7` locked in `.env.example`, `worker/colab_worker.ipynb`, and `docs/SBOM-ML-BOM.md`; confirm clean Colab L4 install and record weight SHA-256 manifest in `L5-COLAB-01`. | **COMMIT PINNED / LIVE L4 INSTALL SMOKE PENDING** |
| `CLAIM-02` | Python inference signature for ACE-Step 1.5 (`2e59c9d00d62c86ddb3d3b779203a20663f001f7`): `generate_music(dit_handler=..., llm_handler=..., params=GenerationParams(...), config=GenerationConfig(...), save_dir=...)` returning `result.success` and `result.audios`, supporting `text2music`, `cover`, `repaint`, and `extend` with strictly StruQ-framed prompts (`payload["struq"]`). Exact VRAM fit and latency on Colab **L4 24 GB** remains to be measured on live GPU. | `PARTIALLY VERIFIED` (signature & StruQ wiring verified; L4 24 GB VRAM/runtime pending live run) | Live L4 24 GB VRAM fragmentation or minor param mismatch could cause inference error or OOM. | Upstream signature wired in `AceStep15Engine` with fail-closed StruQ framing (`worker/tests/test_worker.py`). Execute bounded L4 24 GB smoke test across all 4 task types during `L5-COLAB-02`. | **SIGNATURE VERIFIED / L4 SMOKE TEST PENDING** |
| `CLAIM-03` | `demucs==4.0.1` (`htdemucs`) 4-stem separation uses `demucs.pretrained.get_model("htdemucs")` and `demucs.apply.apply_model(model, wav, split=True, segment=10, device=device)` with sequential VRAM cleanup (`torch.cuda.empty_cache()`) between ACE-Step 1.5 and Demucs. Exact co-installed PyTorch/`torchaudio` wheel compatibility on Colab Ultra remains to be confirmed on live runtime. | `PARTIALLY VERIFIED` (Demucs API & `4.0.1` pin verified; Colab co-install resolution pending live run) | Pip dependency clash or CUDA memory fragmentation when alternating ACE-Step 1.5 and Demucs on L4 24 GB. | `DemucsEngine` implements `get_model("htdemucs")` + `apply_model(..., split=True, segment=10, device=device)` with explicit CUDA cache teardown and bare 4-stem multipart uploads. Confirm co-install in `L5-COLAB-01` & `L5-COLAB-03`. | **API & VERSION PINNED / LIVE L4 SMOKE TEST PENDING** |
| `CLAIM-04` | `google.colab.runtime.unassign()` (in-runtime) and `DELETE /v1beta/runtimes/{id}` (`colaboratory.googleapis.com/v1beta`, VPS hard-stop) release a Google Colab GPU runtime on idle timeout, manual drain, or admin `?force=true`. | `PARTIALLY VERIFIED` (REST schema verified via official discovery doc; live unassign/delete pending smoke run) | Idle or hung worker fails to terminate runtime, causing unintended CU burn. | Confirm both in-runtime `unassign()` and API `DELETE /v1beta/runtimes/{id}` in a live Colab session during `L5-COLAB-04`. | **SCHEMA VERIFIED / LIVE TEST PENDING** |
| `CLAIM-05` | Safari macOS/iPadOS `MediaRecorder` supports `audio/mp4` and Web Audio API synchronized 4-stem playback achieves `< 20 ms` drift using scheduled `AudioBufferSourceNode.start()`. | `INFERENCE` (standard Web API behavior, untested in this codebase) | Safari mic recording or stem sync fails for Apple-ecosystem users. | Execute automated Playwright WebKit E2E tests (`TESTING.md` L4) + manual macOS Safari mic/playback check. | **OPEN (Checkpoint 3/4 Test Gate)** |
| `CLAIM-06` | Colab Ultra estimated CU burn defaults (`CU_RATE_L4_PER_HOUR=3.0`, `CU_RATE_A100_PER_HOUR=11.0`) represent realistic baseline estimates. | `ESTIMATE` (Google varies Colab CU rates dynamically by region/demand) | UI CU meter diverges slightly from Google Colab billing ledger. | Expose `CU_RATE_*` as operator-tunable `.env` variables and label UI telemetry clearly as **"Estimated CU"**. | **ACCEPTED AS CONFIGURABLE ESTIMATE** |
