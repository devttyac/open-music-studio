# Open Music Studio — Product Requirements Document (PRD)

**Document Status:** Baseline v1.0 (Checkpoint 1 — Requirements Contract)
**Product Type:** Self-hosted, multi-user AI music creation, editing, and stem-mixing studio
**License Target:** Public open-source release (zero personal infrastructure, credentials, or private identifiers)

---

## Document Section Contracts (DP-DOC)

| Section | Purpose | Permitted Content | Excluded Content | Authoritative Source | Update Triggers | Completion Criteria |
|---|---|---|---|---|---|---|
| 1. Product Vision & Scope | Define product objective, clean-room architecture boundary, and v1 vs Phase 3 boundaries. | Vision, target users, engine contract, scope table, explicit non-goals. | Low-level SQL DDL, CSS token values, test scripts. | Agreed product charter & owner decisions. | Scope change or phase promotion. | Vision, target personas, and v1/Phase 3 split are unambiguous. |
| 2. Functional Requirements (`FR-01`–`FR-12`) | Specify user-facing studio capabilities and observable acceptance criteria. | Stable `FR-*` IDs, normal flow, error/failure handling, acceptance criteria. | Vendor lock-in claims or unverified upstream API signatures. | Agreed product charter & UI style decision. | Approved feature change or new user workflow. | Every `FR-01`–`FR-12` defines inputs, outputs, exceptions, and observable ACs. |
| 3. Non-Functional Requirements (`NFR-01`–`NFR-14`) | Define security, compliance, reliability, compatibility, observability, and latency SLOs. | Measurable `NFR-*` IDs, quantitative thresholds, enforcement rules. | Implementation-only helper names. | Security, operations, and cross-browser standards. | Security finding, SLO revision, or deployment change. | Every `NFR-01`–`NFR-14` has verifiable pass/fail thresholds. |
| 4. Deferrals & Phase Roadmap | Separate agreed v1 delivery from explicitly deferred Phase 2/3 enhancements. | Deferred item, rationale, owner, revisit trigger. | Presenting deferred items as v1 commitments. | Owner roadmap decisions. | Phase completion or priority change. | Every deferred item states scope, rationale, and revisit trigger. |

---

## 1. Product Vision & Clean-Room Architecture

### 1.1 Vision
Open Music Studio delivers a self-hosted, Suno-parity AI music workstation backed entirely by open-source audio models and permanent local-disk media storage. Users compose tracks from text prompts or custom lyrics, upload or record audio seeds for covers, repaint specific song sections with A/B auditioning, extend tracks, split tracks into 4 stems with an in-browser multitrack mixer, and run batch generation queues — all without recurring SaaS subscriptions, third-party cloud media lock-in, or external LLM API keys in v1.

### 1.2 Clean-Room Architecture Boundary
The system separates permanent control-plane hosting from stateless on-demand GPU compute:

1. **Always-On Control Plane (Docker Compose on a VPS):** Runs the FastAPI web/API server, persistent local-disk audio/waveform storage, SQLite WAL database (swappable to PostgreSQL via `DATABASE_URL`), Nginx TLS reverse proxy, and a scoped Tailscale sidecar (`tag:open-music-studio`).
2. **Stateless On-Demand GPU Worker (4 interchangeable modes — Headless Colab API Auto-Wake, Manual Colab Notebook, Local CUDA GPU, or Modal / Custom Webhook):** Connects outbound over HTTPS to `/api/worker/*` using a bearer token. Executes pinned open-source **ACE-Step 1.5** (`text2music`, `cover`, `repaint`, `extend`) and **Demucs (`htdemucs`)** 4-stem separation, streams heartbeats and artifacts back to the VPS, caches model weights on local SSD / Modal Volumes / optional single-file Google Drive archive, and automatically releases cloud GPU runtimes after configurable idle periods to prevent Compute Unit (CU) or dollar waste.
3. **Swappable Engine Contract:** Job payloads and worker adapters isolate model-specific parameters behind a versioned engine interface (`engine_id`), enabling Phase 3 backends such as **YuE2-3B** and local **Apple Silicon MLX** workers without changing the web UI or database schema.

### 1.3 Target Personas
- **Studio Creator (Standard User):** Composes, edits, records/uploads seeds, mixes stems, manages workspaces, monitors personal quota and CU spend.
- **Studio Administrator (Admin Role):** Provisions and restricts users, resets MFA, sets per-user quotas and feature flags, audits tamper-evident logs, monitors global GPU/disk telemetry, and executes dry-run-previewed housekeeping cleanup.

### 1.4 Explicit v1 Non-Goals
- Public unauthenticated internet access to the Studio UI (UI is strictly private over the scoped Tailscale network; only `/api/worker/*` is exposed publicly over HTTPS).
- Mandatory external commercial LLM API keys (v1 `Simple` mode uses ACE-Step 1.5's built-in Qwen LM planner).
- Multi-region active-active clustering or S3 object-store replication (v1 stores media permanently on VPS local disk with backup-friendly layout).

---

## 2. Functional Requirements (`FR-01`–`FR-12`)

### `FR-01` — Multi-View Suno-Parity Studio Shell
The application renders a responsive studio shell implementing the approved **Style 6 (Modern Studio Craft)** visual system:
- **Top Bar:** Workspace selector dropdown, live GPU/CU status capsule (worker online/offline/draining state, GPU model, session CU burn, idle shutdown countdown), **Shut Down GPU** trigger button, and a live `Light | Dark` theme toggle persisted per browser.
- **Left Navigation Rail:** Primary routes for `Create`, `Studio`, `Library`, `Seeds & Voices`, `Stats & Usage`, `Admin` (visible only to `admin` role), and `Help & Wiki`.
- **Sticky Bottom Audio Player:** Persistent transport bar with Play/Pause, seek scrubber, elapsed/total duration, active track title/version badge, volume control, audio output device switcher (`NFR-09`), and quick link to open the active track in `Studio`.

**Acceptance Criteria:**
- `AC-FR01-1`: Every authenticated user with verified MFA sees all 6 standard navigation views; `Admin` renders exclusively for users with `role = admin` and returns HTTP `403` on direct API access for non-admins.
- `AC-FR01-2`: Toggling `Light | Dark` updates surface, text, border, and waveform tokens immediately without page reload and persists across reloads.
- `AC-FR01-3`: Navigating between `Create`, `Studio`, `Library`, and `Help & Wiki` keeps audio playback uninterrupted in the sticky bottom player.

---

### `FR-02` — Create Composer (`Simple` & `Custom` Modes)
The `Create` view provides two authoring modes:
- **`Simple` Mode:** Accepts a natural-language song description, instrumental toggle, duration target, and batch count (`1`–`4`). Uses ACE-Step 1.5's built-in Qwen LM planner to expand prompt structure and lyrics with zero external LLM API keys in v1 (an optional external LLM adapter hook is reserved for Phase 3).
- **`Custom` Mode:** Accepts structured lyrics with quick-insert section chips (`[Verse]`, `[Chorus]`, `[Bridge]`, `[Solo]`, `[Intro]`, `[Outro]`), **Style of Music** tags, **Exclude Styles** negative tags, BPM, Duration (seconds), explicit or randomized **Seed**, and **Batch Size (`1`–`4`)**.

**Acceptance Criteria:**
- `AC-FR02-1`: Submitting a valid `Simple` or `Custom` form enqueues `N` (`1 <= N <= user.max_batch_size`) generation jobs linked to the active workspace and returns HTTP `202` with job IDs.
- `AC-FR02-2`: Clicking a section chip inserts the tag at the current cursor position in the lyrics editor without overwriting existing text.
- `AC-FR02-3`: Invalid bounds (empty prompt in `Simple`, duration outside `10`–`300` s, BPM outside `40`–`240`, batch size exceeding user cap) are rejected client-side and server-side with HTTP `422` and field-level error messages.

---

### `FR-03` — Live Take Feed & Collapsible Right Inspector Drawer
The `Create` view displays a live reverse-chronological Take Feed alongside a collapsible Right Inspector Drawer:
- Streams real-time job state transitions (`queued` → `claimed` → `running` → `completed` | `failed` | `cancelled`) over Server-Sent Events (SSE) without full-page polling.
- Each take card supports one-click audition (loads into sticky bottom player), Like/Star toggle, workspace reassignment, download (`.wav` / `.mp3`), **Open in Studio**, and **Reuse Prompt / Copy Seed**.
- The Right Inspector Drawer displays full generation metadata (prompt, style tags, exclude tags, seed, BPM, engine ID, phase timings), editable title/notes, and a **Lineage Tree** linking parent tracks to covers, repaints, extensions, and stem splits.

**Acceptance Criteria:**
- `AC-FR03-1`: SSE pushes each status transition to the owning user's active browser tab within `1000 ms` of database commit; users never receive events belonging to another `user_id`.
- `AC-FR03-2`: Clicking **Reuse Prompt** populates the Composer form with the selected track's exact mode, lyrics, style tags, exclude tags, BPM, and seed.
- `AC-FR03-3`: The Lineage Tree renders parent → child relationships across cover, repaint, and extend operations and navigates to any node on click.

---

### `FR-04` — Covers / Audio Seed Upload & In-Browser Mic Recording
Users can supply reference audio to generate stylized covers (`ACE-Step 1.5` `task_type="cover"`):
- **File Upload:** Accepts `.wav`, `.mp3`, `.m4a`, and `.flac` up to `50 MB` and `8 minutes` duration.
- **In-Browser Microphone Recording:** Records directly from any user-selected connected microphone (`NFR-09`) with live input level meter, elapsed timer, pause/stop, and local preview before upload.
- **Cover Generation Controls:** Attaches the uploaded or recorded audio seed to a Composer job with cover adherence/strength slider, target style tags, optional custom lyrics, and seed controls.

**Acceptance Criteria:**
- `AC-FR04-1`: Uploading a valid `.wav`/`.mp3`/`.m4a`/`.flac` file validates magic bytes, rejects files `> 50 MB` or `> 480 s` with HTTP `413`/`422`, strips container metadata via `ffmpeg`, normalizes to 48 kHz PCM WAV, computes waveform peaks, and stores the clip under a UUID filename.
- `AC-FR04-2`: Recording from a connected microphone in Chromium (`audio/webm` fallback) or Safari (`audio/mp4` fallback) uploads and normalizes cleanly into an attachable `audio_seeds` record.
- `AC-FR04-3`: Submitting a Cover job records `parent_seed_id` in track lineage and dispatches `task_type="cover"` to the worker.

---

### `FR-05` — Dedicated Studio View (`Replace Section` & A/B Audition)
The `Studio` view is a focused track editing workbench:
- Renders a high-resolution master stereo waveform sourced from precomputed peak JSON (`NFR-13`) with zoom, playhead scrubbing, and loop playback.
- Provides draggable **Replace Section** `[start_sec, end_sec]` bracket handles directly over the waveform.
- Allows inline editing of lyrics and style tags scoped to the selected section, then dispatches `ACE-Step 1.5` `task_type="repaint"`.
- Supports **A/B Audition** toggling smoothly between the Original take and the Candidate repaint take across the edited region before committing the candidate as a new child track version (original remains immutable).

**Acceptance Criteria:**
- `AC-FR05-1`: Dragging `[start, end]` brackets enforces `end - start >= 2.0 s` and stays within `[0, track.duration_sec]`.
- `AC-FR05-2`: Submitting **Replace Section** enqueues a `repaint` job referencing `parent_track_id`, `start_sec`, `end_sec`, and edited text/style inputs.
- `AC-FR05-3`: When the candidate completes, the user can toggle `A (Original)` vs `B (Candidate)` at synchronized playback timestamps and either **Commit as New Version** (creating an immutable child track in lineage) or **Discard Candidate**.

---

### `FR-06` — Extend Track
From `Studio` or the Inspector Drawer, users can continue an existing track forward from a chosen timestamp (defaulting to track end):
- Accepts continuation lyrics, style prompt adjustments, target extension duration, and seed.
- Dispatches an `extend` job via the ACE-Step 1.5 adapter and produces a seamless extended child track linked in lineage.

**Acceptance Criteria:**
- `AC-FR06-1`: Extending a track creates a new immutable child track with `parent_track_id` set, `operation = "extend"`, and `extend_from_sec` recorded.
- `AC-FR06-2`: The original parent track audio and metadata remain unchanged.

---

### `FR-07` — On-Demand Demucs 4-Stem Split & Synchronized Web Audio Mixer
Users can split any completed track into 4 stems (`vocals`, `drums`, `bass`, `other`) using **Demucs (`htdemucs`)** on the GPU worker:
- **Multitrack Mixer (in `Studio`):** Loads all 4 stems into a synchronized Web Audio API graph with sample-accurate shared playhead, per-stem **Mute (`M`)**, **Solo (`S`)**, and **Volume (`0%`–`150%`)** sliders.
- **Exports:** Supports downloading any individual stem as `.wav` or downloading all 4 stems bundled as a single `.zip` archive.
- **Saved Mix States:** Persists per-track stem Mute/Solo/Volume settings to the server so reloading `Studio` restores the exact mix (`FR-11`).

**Acceptance Criteria:**
- `AC-FR07-1`: Triggering **Split Stems** on a track without existing stems enqueues a `stem_split` job; re-clicking while active or already split prevents duplicate GPU work unless the user explicitly chooses **Re-split**.
- `AC-FR07-2`: Playing stems in the Web Audio mixer keeps all 4 channels synchronized (drift `< 20 ms` across seek/pause/resume) and updates Mute/Solo/Volume gain nodes in real time without audio glitches.
- `AC-FR07-3`: Downloading individual stems and the 4-stem ZIP returns verified non-empty WAV files owned by the authenticated user.

---

### `FR-08` — Workspaces, Library Search/Filter & `Seeds & Voices`
- **Workspaces:** Users can create, rename, and switch between named Workspaces (e.g., `Workspace 01`, `Synthwave EP`) to group drafts, tracks, and batches.
- **Library View:** Provides full-text search (title, lyrics, style tags) and structured filters (Workspace, Starred/Liked, Job Type: `text2music`/`cover`/`repaint`/`extend`, Has Stems, Date Range, Sort Order).
- **`Seeds & Voices` View:** Manages reusable uploaded/recorded audio reference clips (rename, tag, audition, delete, one-click **Use as Cover Seed**) and exposes a Phase 3-ready schema/tab placeholder for **Personas / A100 LoRA Voice Profiles**.

**Acceptance Criteria:**
- `AC-FR08-1`: Creating a workspace makes it immediately selectable in the Top Bar switcher and filters the Create Take Feed and Library accurately.
- `AC-FR08-2`: Library search + multi-facet filters return only tracks owned by the authenticated user in `< 150 ms` (`NFR-13`).
- `AC-FR08-3`: Deleting an audio seed removes the file on disk and blocks deletion or warns cleanly if active queued jobs still reference it.

---

### `FR-09` — Colab Ultra Background Worker CU Protection
To protect Google Colab Compute Units (CU), the VPS and worker enforce active runtime telemetry and shutdown guards:
- Worker sends authenticated heartbeats every `15 s` reporting `worker_id`, `gpu_model` (`L4`/`A100`/etc.), `vram_used_mb`, `vram_total_mb`, `uptime_sec`, `idle_sec`, `active_job_id`, and `estimated_cu_burned`.
- Idle auto-shutdown timer (default `15 min`, configurable per deployment or runtime policy) triggers graceful `google.colab.runtime.unassign()` when no jobs are running or queued.
- Top Bar **Shut Down GPU** button initiates **Drain & Shut Down GPU**: stops claiming new jobs, allows the active job (if any) to finish and upload cleanly (or cancels immediately on confirmed force-stop), and instructs the worker to call `google.colab.runtime.unassign()`.

**Acceptance Criteria:**
- `AC-FR09-1`: Top Bar GPU capsule transitions accurately across `Offline`, `Online (Idle — Auto-off in MM:SS)`, `Busy (Job ID)`, and `Draining`.
- `AC-FR09-2`: Clicking **Shut Down GPU** transitions the worker to `draining`; once active work finishes, the worker receives `command = "shutdown"` on its next poll/heartbeat and invokes `runtime.unassign()`.
- `AC-FR09-3`: When no heartbeat arrives for `> 45 s`, the VPS marks the worker `offline` (or `waking` while serverless auto-wake is active) and surfaces either the live `Waking GPU…` status (`SERVERLESS_PROVIDER=colab|modal|webhook`) or a clear manual worker-start prompt (`SERVERLESS_PROVIDER=none`). Admins can also invoke `POST /api/worker-control/shutdown?force=true` to issue a hard-stop (`DELETE /v1beta/runtimes/{id}` on Headless Colab).

---

### `FR-10` — Batch Jobs Queue
Users can run both quick inline batches and bulk queued batches:
- **Inline Batches:** `1`–`4` parallel/sequential takes from the Create Composer (`FR-02`).
- **Bulk Batch Import:** Upload or paste a JSON or CSV list of prompt, cover, or stem-split specifications into a named `batch_job`.
- **Queue Controls:** Displays per-item progress (`completed / total`, `failed`, `remaining`), supports **Pause Batch**, **Resume Batch**, **Cancel Remaining**, respects admin per-user caps (`NFR-05`, `NFR-14`), and offers an **Auto-Drain & Shut Down GPU When Batch Completes** toggle (`FR-09`).

**Acceptance Criteria:**
- `AC-FR10-1`: Importing a valid CSV/JSON batch creates a `batch_job` and child `jobs` rows in one transaction; malformed rows fail validation with row-number errors before any job is enqueued.
- `AC-FR10-2`: Clicking **Cancel Remaining** marks all `queued` items in the batch `cancelled` without corrupting already `completed` tracks or interrupting an in-flight upload mid-write.
- `AC-FR10-3`: Enabling **Auto-Shut Down GPU on Completion** automatically triggers worker drain (`FR-09`) once the final item reaches a terminal state and no other user has queued work.

---

### `FR-11` — Save Work & Safe Resume
User creative work survives browser crashes, tab closes, network drops, and Colab disconnects:
- **Composer Draft Autosave:** Debounced (`1000 ms`) autosave to both browser `localStorage` and server-side `composer_drafts` per `(user_id, workspace_id)`.
- **Saved Stem Mix States:** Persists per-track stem Mute/Solo/Volume states on change (debounced `500 ms`).
- **Crash-Safe Lease-Backed Jobs:** Every claimed job carries a `lease_expires_at` timestamp extended by worker heartbeats; if a Colab runtime disconnects mid-job, the VPS automatically re-queues the job (up to `max_attempts = 3`) or marks it `failed` with a clear retry action once retries exhaust.

**Acceptance Criteria:**
- `AC-FR11-1`: Typing lyrics/style in `Create`, closing the browser tab, and logging back in on another browser restores the exact saved draft for that workspace.
- `AC-FR11-2`: Simulating a worker disconnect (stopping heartbeats mid-job) causes the VPS lease reaper to transition the stuck job back to `queued` within `WORKER_LEASE_SECONDS + 15 s` with incremented `attempt_count`.
- `AC-FR11-3`: Reloading `Studio` restores saved stem Mute/Solo/Volume settings verbatim.

---

### `FR-12` — In-App Help & Operations Wiki
The `Help & Wiki` view (`/wiki`) renders curated Markdown documentation directly from `docs/wiki/*.md`:
- Includes **User Guide** (`docs/wiki/user-guide.md`), **Operations & Deployment Guide** (`docs/wiki/ops-deployment.md`), and **Security & MFA Guide** (`docs/wiki/security-and-mfa.md`).
- Renders sanitized HTML (strict XSS allowlist, no raw script execution) with client-side heading navigation and instant keyword filtering.

**Acceptance Criteria:**
- `AC-FR12-1`: All three wiki documents load cleanly in `/wiki` in both Light and Dark themes with working anchor links and zero console errors.
- `AC-FR12-2`: Raw `<script>` or inline event-handler payloads in Markdown are stripped before rendering (`NFR-04`).

---

## 3. Non-Functional Requirements (`NFR-01`–`NFR-14`)

### `NFR-01` — Multi-User Authentication, Mandatory TOTP MFA & Anti-IDOR Isolation
- Password hashing uses **Argon2id** with strong memory/time parameters.
- **Mandatory TOTP MFA (RFC 6238):** New users must complete QR enrollment + code verification before any studio route (`/api/workspaces`, `/api/tracks`, `/api/jobs`, `/api/seeds`, etc.) unlocks.
- **Recovery Codes:** Enrollment generates **10 single-use recovery codes** displayed once and stored hashed (Argon2id or HMAC-SHA256 with per-code salt); consuming a code invalidates it immediately and logs an audit event.
- **Sessions & CSRF:** Server-side revocable sessions stored in `sessions` table, delivered via `HttpOnly`, `Secure` (when TLS/prod), `SameSite=Lax` cookies; all state-mutating endpoints require CSRF double-submit or synchronizer token validation.
- **Rate Limiting:** Per-IP and per-account sliding-window rate limits on `/api/auth/login`, `/api/auth/mfa/verify`, and `/api/auth/mfa/recovery` (e.g., 5 attempts / 15 min lockout with exponential backoff).
- **Anti-IDOR:** Every user-owned resource query filters unconditionally by `owner_user_id == current_user.id` (returning `404` or `403` on cross-user ID probes; never leaking existence across users).

### `NFR-02` — Tamper-Evident Append-Only Audit Logging
- Security-sensitive and administrative actions (login success/failure, MFA enrollment/verify/reset, recovery code use, session revoke, user create/disable, quota change, batch cancel, worker token auth failure, GPU shutdown, housekeeping dry-run & execution) append to `audit_events`.
- Each record includes `seq_id`, `timestamp_utc`, `actor_user_id`, `action`, `target_type`, `target_id`, `ip_address`, `correlation_id`, `metadata_json` (scrubbed of passwords, TOTP secrets, bearer tokens, and raw recovery codes), `prev_hash`, and `entry_hash = SHA-256(prev_hash || canonical_payload)` forming a verifiable hash chain.
- Admins can export filtered logs as **JSONL** or **CSV** and trigger an on-demand hash-chain integrity check.

### `NFR-03` — Statistics & Usage Telemetry
- `Stats & Usage` page displays per-user metrics (jobs by type, tracks created, disk used vs quota MB, estimated CU consumed today/month, job success/failure rate) and — for admins — global studio totals across all users, `p50`/`p95` queue wait and GPU inference latencies, and worker utilization history.

### `NFR-04` — Prompt Injection & Media Upload Safeguards
- Strict input length and character-set validation on all text fields (lyrics `<= 8000 chars`, style `<= 1000 chars`, titles `<= 160 chars`).
- Zero `shell=True`, `eval`, `exec`, or dynamic template injection anywhere in backend or worker code; all `ffmpeg` / subprocess invocations pass fixed argument arrays (`list[str]`).
- **StruQ Structured Delimiter Framing:** User-authored prompts passed into ACE-Step 1.5's Qwen LM planner are isolated inside explicit structured data envelopes, never concatenated into privileged system instruction strings.
- **Upload Hardening:** Inspect magic bytes (file signature) against allowlist (`.wav`, `.mp3`, `.m4a`, `.flac`, `.webm` mic capture), enforce size (`<= 50 MB`) and duration (`<= 480 s`) limits, strip all embedded EXIF/ID3/container metadata via `ffmpeg` re-encode to PCM WAV, and store files under random UUIDv4 filenames inside non-executable storage paths (preventing path traversal).
- **Mandatory Security Gate:** Codebase must pass the Option C Prompt Injection Gate (`verify_gate_inputs.py` + `pi-defense-specialist` where triggered) and independent `security-review-agent` review before completion/release.

### `NFR-05` — Admin RBAC & Individual User Restrictions
- Admins can create users, enable/disable accounts (immediately revoking active sessions), force password reset, and reset MFA (forcing re-enrollment on next login).
- Per-user configurable controls stored in `usage_quotas`:
  - `daily_job_limit`, `monthly_job_limit`
  - `max_batch_size`
  - `monthly_cu_budget` / `monthly_gpu_minutes_budget`
  - `storage_quota_mb`
  - Feature flags: `can_use_covers`, `can_use_stems`, `can_use_batch`
- Enforcement occurs server-side before job insertion or file persistence, returning HTTP `403` (feature disabled) or `429` (quota exceeded) with clear remaining allowance details.

### `NFR-06` — Regular Scheduled Housekeeping, Retention Policies & Dry-Run Ad-Hoc Cleanup
- Background housekeeping runner executes on a configurable daily schedule (`retention_policies` table) covering:
  - Failed/temporary staging artifacts (`default: 24 hours`)
  - Unstarred tracks past retention (`default: 30 days`, disabled if set to `0`)
  - Unused stem caches past retention (`default: 14 days`)
  - Expired/revoked sessions (`default: 7 days`)
- **Mandatory Dry-Run Preview:** Admin one-button ad-hoc cleanup MUST execute a dry-run query first, returning exact item counts, reclaimed bytes, and sample target IDs with a short-lived `dry_run_token`. Deletion executes only when the admin confirms with that matching `dry_run_token` and records an `audit_events` entry.

### `NFR-07` — Docker Compose Hosting & Scoped Tailscale Sidecar Isolation
- Entire VPS control plane deploys via a single `docker-compose.yml` (`app`, `nginx`, `tailscale` sidecar).
- **Tailscale Sidecar Isolation:** Sidecar authenticates using an ephemeral or tagged key (`TS_AUTHKEY`) scoped to `tag:open-music-studio`. Shipped ACL template grants invited studio users TCP access **strictly** to `tag:open-music-studio:443` (or internal proxy port) and denies access to host SSH, Syncthing, local LAN subnets, and all other tailnet devices.
- **Nginx Split Ingress:** Public TLS listener (`PUBLIC_WORKER_DOMAIN:443`) proxies **exclusively** `/api/worker/*` (with rate limiting, strict body size caps, and bearer token verification); every other path on the public listener returns HTTP `404`. Studio UI and `/api/*` are reachable solely via the private Tailscale interface.

### `NFR-08` — Save Work & Safe Resume Durability
- SQLite runs with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, and `PRAGMA foreign_keys=ON`; PostgreSQL uses transactional `READ COMMITTED` isolation with explicit `FOR UPDATE SKIP LOCKED` (or equivalent atomic claim semantics) for worker job claiming.
- Audio artifact writes use atomic temp-file + `os.fsync` + `os.replace` so partial uploads never corrupt committed tracks.
- Worker job leases recover automatically from unexpected Colab runtime termination without losing user drafts or completed sibling tracks.

### `NFR-09` — External Audio Device Agnostic Compatibility
- **Input (Microphone):** Enumerates available audio input devices via `navigator.mediaDevices.enumerateDevices()`, provides a device picker + live Web Audio `AnalyserNode` level meter, and binds selected `deviceId` to `getUserMedia()`.
- **Output (Playback):** Supports output device switching via `HTMLMediaElement.setSinkId()` where supported (Chromium) and gracefully falls back to a clearly labeled "System Default Output (Managed by OS/Safari)" indicator on browsers without `setSinkId()`.
- **Hot-Plug Handling:** Subscribes to `navigator.mediaDevices.ondevicechange` to refresh device lists cleanly when USB DACs, audio interfaces, or Bluetooth headsets connect/disconnect.
- **Server Normalization:** All uploaded and recorded audio is normalized server-side via `ffmpeg` to consistent `48 kHz` stereo WAV for downstream model compatibility.

### `NFR-10` — Chromium & Safari Cross-Browser Compatibility
- **MediaRecorder Matrix:** Dynamically detects supported recording MIME types (`audio/webm;codecs=opus` on Chromium, `audio/mp4` / `audio/aac` on Safari) and uploads with declared container metadata normalized server-side.
- **Safari AudioContext Unlock:** Creates/resumes `AudioContext` strictly inside user-gesture handlers (`click`/`pointerdown`) so Web Audio stem mixing and mic meters work reliably on macOS Safari and iPadOS/iOS Safari.
- **HTTP `206 Partial Content` Streaming:** Audio endpoints strictly implement RFC 9110 `Range`, `Content-Range`, `Accept-Ranges: bytes`, and accurate `Content-Length` headers required by Safari's `<audio>` element.
- **Automated Verification:** Playwright E2E suite runs against both **Chromium** and **WebKit** engines (`TESTING.md`).

### `NFR-11` — Clean Public Open-Source Release Separation
- Repository contains zero personal IPs, hostnames, emails, tokens, or private deployment paths.
- All environment-specific values load from `.env` (documented in `.env.example`), paired with generic Docker Compose, Nginx, Tailscale ACL, and Colab notebook templates plus the in-app User & Ops Wikis (`FR-12`).

### `NFR-12` — Monitoring & Observability
- Structured JSON application logs including `timestamp`, `level`, `correlation_id`, `user_id` (nullable), `job_id` (nullable), `route`, `status_code`, and `duration_ms` — never logging secrets or raw credentials.
- Health endpoints: `GET /healthz` (process liveness) and `GET /readyz` (DB connectivity + writable `STORAGE_ROOT` check).
- Private Prometheus metrics endpoint (`GET /metrics`, blocked on public Nginx listener) exporting job queue depth, job duration histograms, worker online/CU gauge, HTTP request latency, and disk usage.
- Optional **ASOF 3-State Telemetry Hook** (`ASOF_SPOOL_DIR`): When configured by an operator running scheduled housekeeping, emits standard `started` / `succeeded` / `failed` JSON spool events; remains completely inert (`no-op`) when unset.

### `NFR-13` — Measurable Latency & Responsiveness SLOs
- **API CRUD (`GET`/`POST`/`PATCH` non-media):** `p95 < 150 ms` under nominal load (10 concurrent studio users).
- **Audio First-Byte Streaming:** `< 200 ms` time-to-first-byte via HTTP `206 Range` streaming direct from local disk.
- **Waveform Rendering:** Precomputed peak JSON (`~4 KB`, 1000–2000 min/max stereo pairs) served alongside track metadata so waveforms paint in `< 100 ms` without downloading the full WAV file first.
- **Warm Worker Pickup:** `< 500 ms` from job enqueue to worker `claimed` transition while a Colab worker is actively long-polling (`WORKER_LONG_POLL_SECONDS=20`).
- **Split Phase Timings:** Every job records and surfaces `queue_wait_ms`, `gpu_infer_ms`, `upload_ms`, and `total_ms` for transparent bottleneck analysis.

### `NFR-14` — Batch Jobs Concurrency, Fairness & Quota Enforcement
- Worker claims jobs using **round-robin per-user fairness** across queued jobs so one user's 20-item bulk batch cannot starve another user's single interactive generation.
- Every batch item counts against the owning user's `daily_job_limit`, `monthly_job_limit`, `monthly_cu_budget`, and `storage_quota_mb` (`NFR-05`); quota validation runs both at batch submission and before each item claim.
- Configurable global max active jobs per worker (`1` GPU job at a time on L4 to prevent VRAM OOM) with optional concurrent stem upload pipelining.

---

## 4. Deferrals & Phase Roadmap

| Deferred Capability | Target Phase | Rationale | Owner | Revisit Trigger |
|---|---|---|---|---|
| Optional external LLM lyrics/prompt enhancer hook | Phase 3 | Keep v1 100% zero-API-key using ACE-Step 1.5's built-in Qwen LM planner. | Repo Owner | After v1 stability & user demand for custom LLM providers. |
| **YuE2-3B** engine adapter | Phase 3 | Establish stable engine contract with ACE-Step 1.5 first; YuE2-3B requires distinct VRAM/inference pipeline. | Repo Owner | After Checkpoint 4 live Colab L4 production validation. |
| Local **Apple Silicon MLX** worker adapter | Phase 3 | v1 prioritizes Google Colab Ultra L4/A100 for universal access without local Apple Silicon hardware. | Repo Owner | Once upstream MLX weights/ports for ACE-Step 1.5 stabilize. |
| **Personas / A100 LoRA Voice Profiles** training & management | Phase 3 | `Seeds & Voices` v1 establishes reference audio clips and extensible DB schema; LoRA training requires dedicated A100 training jobs. | Repo Owner | After v1 cover/repaint workflows pass live acceptance. |
| Matching Light + Dark Brand Logo SVG/PNG assets | Checkpoint 1b / 2 | Dedicated `/visual-craft` logo design pass scheduled immediately after PRD/Design approval. | Repo Owner | Before Frontend Shell implementation in Checkpoint 3. |
