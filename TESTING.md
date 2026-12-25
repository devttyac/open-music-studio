# Open Music Studio — Verification & Testing Strategy (`TESTING.md`)

**Test Architecture:** Test Pyramid 2.0 (`/test-orchestrate`)
**Application Archetype:** `mixed` (`web_ui` + `api_service` + stateless Python GPU worker)
**Requirements & Design Baselines:** `docs/PRD.md` (`FR-01`–`FR-12`, `NFR-01`–`NFR-14`), `docs/DESIGN.md`

---

## Document Section Contracts (DP-DOC)

| Section | Purpose | Permitted Content | Excluded Content | Authoritative Source | Update Triggers | Completion Criteria |
|---|---|---|---|---|---|---|
| 1. Test Pyramid 2.0 Scope & Gates | Define testing layers, required orchestrator routing, and release blockers. | Layer matrix, archetype declaration, pass/fail thresholds, non-waivable gates. | Self-certified pass verdicts. | Test Pyramid 2.0 contract & `docs/PRD.md`. | New surface or layer policy change. | All L1–L5 surfaces and release gates are defined. |
| 2. L1–L2 Unit & Component Matrix | Specify deterministic backend and frontend unit/component test suites. | Test IDs, target modules, inputs, expected assertions. | Network-dependent flaky tests. | `DESIGN.md` (`CMP-1`–`CMP-5`). | Component API change. | Covers auth, quotas, audit chain, StruQ, UI controls, audio graph math. |
| 3. L3 Staging Integration Matrix | Specify real-DB, real-`ffmpeg`, mock-worker, and proxy integration checks. | Test IDs, SQLite/Postgres parity, Range streaming, lease reaper, Nginx split check. | Pure unit mocks substituting for real `ffmpeg`/DB/Range behavior. | `PRD.md` (`NFR-04`–`NFR-14`) & `DESIGN.md`. | Schema, media, or worker protocol change. | Every cross-boundary contract verified with real runtime dependencies. |
| 4. L4 Playwright Chromium + WebKit E2E | Specify black-box browser E2E flows across both Chromium and Safari/WebKit. | End-to-end journeys, browser matrix, SLO assertions, theme/a11y checks. | Unit-only assertions. | `PRD.md` (`FR-01`–`FR-12`, `NFR-09`, `NFR-10`). | UI flow or browser support change. | Full critical path verified in both Chromium and WebKit. |
| 5. Security, PI & Repo Hygiene Checks | Specify negative security/PI tests and pre-release public-repo leak scans. | Negative test vectors, Option C PI gate, `security-review-agent` gate, regex hygiene. | Claims of security clearance without independent review. | `PRD.md` (`NFR-01`, `NFR-02`, `NFR-04`, `NFR-11`). | New untrusted input or security control. | Zero-leak scan + negative security vectors + independent gates specified. |
| 6. Live Colab Ultra L4 Smoke Checklist | Specify live GPU verification for upstream `DP-CLAIM` items and CU shutdown. | Step-by-step live L4 checks, pass criteria, evidence fields. | Treating mocked worker tests as proof of Colab GPU execution. | `DESIGN.md` §7 (`DP-CLAIM`). | Model pin or Colab runtime update. | All 4 ACE-Step tasks, Demucs stems, and `runtime.unassign()` verified live. |

---

## 1. Test Pyramid 2.0 Scope & Release Gates

Automated verification runs via `/test-orchestrate` across four automated layers (`L1`–`L4`), paired with independent security review and a live Colab Ultra L4 smoke test before public release:

| Layer | Runner / Owner | Target Environment | Blocking Gate |
|---|---|---|---|
| **L1–L2 Unit & Component** | `pytest` (backend + worker) & `vitest` + Testing Library (frontend) (`unit-component-tester`) | Local ephemeral / CI | Must pass 100% with zero skipped security assertions |
| **L3 Staging Integration** | `pytest` against live SQLite WAL + PostgreSQL Docker container + real `ffmpeg` + mock HTTP worker + Nginx test config (`integration-data-tester`) | Docker Compose test profile | Must pass 100%; mocked tests alone cannot certify `ffmpeg`, Range streaming, or DB locking |
| **L4 Black-Box E2E** | Playwright **Chromium + WebKit** (`ui-api-e2e-tester`) | Ephemeral local/Docker stack w/ deterministic mock GPU worker | Must pass 100% on **both** Chromium and WebKit (new-feature E2E + existing regression) |
| **Security & PI Gate** | `verify_gate_inputs.py` + `pi-defense-specialist` (Option C) + `security-review-agent` | Repo snapshot | Independent verdict required; zero unmitigated C/H/M/L security findings |
| **L5 / Live GPU Smoke** | Operator-supervised live Google Colab Ultra L4 (`24 GB`) run | Staging VPS + Colab Ultra L4 | Required before v1.0 tag to resolve `DP-CLAIM` items `CLAIM-01`–`CLAIM-04` |

---

## 2. L1–L2 Unit & Component Test Matrix

### 2.1 Backend & Worker Unit Tests (`pytest`)
| Test ID | Scope | Key Assertions |
|---|---|---|
| `L1-SEC-01` | `auth.py`, `mfa.py`, `csrf.py`, `rate_limit.py` | Argon2id hashing/verification; RFC 6238 TOTP valid window (`±1` step) and replay rejection (`last_used_step`); 10 recovery codes generated once, single-use consumption invalidation; CSRF mismatch returns `403`; 6th failed login/MFA triggers `429` lockout. |
| `L1-SEC-02` | `struq.py`, `wiki.py`, `media.py` (magic bytes) | StruQ wraps user prompt/lyrics inside structured JSON envelope without raw instruction interpolation; Wiki sanitizer strips `<script>`, `onerror=`, `javascript:` URIs; magic-byte validator rejects disguised executables/polyglots/HTML files masquerading as `.wav`/`.mp3`. |
| `L1-SEC-03` | `audit.py` | Hash chain `SHA-256(prev_hash \|\| canonical_payload)` verifies intact sequence; modifying or deleting any single row causes `verify_chain()` to fail and identify the broken `seq_id`; secret scrubber redacts `password`, `totp`, `token`, `recovery` keys before write. |
| `L1-API-02` | `jobs.py` / Pydantic schemas | Rejects empty `Simple` prompt, duration `<10s` or `>300s`, BPM `<40` or `>240`, lyrics `>8000` chars, style `>1000` chars, repaint window `<2.0s` (`422`). |
| `L1-API-03` | `quotas.py`, `batches.py` | Enforces `daily_job_limit`, `monthly_job_limit`, `max_batch_size`, `storage_quota_mb`, `monthly_cu_budget`, and `can_use_covers`/`can_use_stems`/`can_use_batch` flags (`403`/`429`); CSV/JSON batch validator aborts entire import if any row fails validation and reports exact row index. |
| `L1-HYGIENE-01` | Repository hygiene script | Scans tracked repo files for personal IPv4/Tailscale literals, private emails, `.env` files, hardcoded secrets, and verifies `.env.example` contains placeholders only. |

### 2.2 Frontend Component Tests (`vitest` + `@testing-library/react`)
| Test ID | Scope | Key Assertions |
|---|---|---|
| `L2-FE-01` | `AppShell.tsx`, `TopBar.tsx` | Renders 6 standard nav items for `user`, 7 incl. `Admin` for `admin`; `Light \| Dark` switch toggles `data-theme` and persists to `localStorage`; GPU capsule displays `Offline` / `Ready` / `Busy` / `Draining` states accurately. |
| `L2-FE-02` | `CreateView.tsx`, `useDraftAutosave.ts` | Switching `Simple` ↔ `Custom` preserves fields; section chips (`[Verse]`, `[Chorus]`, etc.) insert at cursor index; debounced autosave triggers server `PUT /api/drafts/{ws}` and `localStorage` write. |
| `L2-FE-03` | `WaveformEditor.tsx` | Draggable `[start, end]` brackets clamp to `[0, duration]` and enforce `end - start >= 2.0 s`; A/B toggle switches active source cleanly while retaining timestamp. |
| `L2-FE-04` | `StemMixerEngine.ts`, `DeviceManager.ts` | Mute/Solo gain truth table (`M` overrides non-solo; `S` isolates soloed stems; multiple `S` combines); `DeviceManager` uses `setSinkId()` when present and displays Safari OS-default fallback text when absent; refreshes list on `devicechange`. |

---

## 3. L3 Staging Integration Test Matrix

Executed against real SQLite WAL **and** a real PostgreSQL container (`DATABASE_URL` parametrized), real `ffmpeg`/`ffprobe` binaries, and an in-process mock HTTP worker speaking the real `/api/worker/*` protocol:

| Test ID | Verification Target | Concrete Scenario & Pass Criterion |
|---|---|---|
| `L3-INT-01` | Auth, MFA, Anti-IDOR, Audit & DB Parity | Run Alembic migrations cleanly on both SQLite WAL and PostgreSQL. Verify User A cannot `GET`/`PATCH`/`DELETE`/stream User B's workspace, draft, track, stem, seed, or batch (`404`); pre-MFA session receives `403` on all studio routes; audit export produces valid JSONL/CSV with verified hash chain. |
| `L3-INT-02` | Real `ffmpeg` Media Pipeline & HTTP `206 Range` Streaming | Upload real synthetic `.wav`, `.mp3`, `.m4a`, `.flac`, and `.webm` samples with injected EXIF/ID3 tags. Verify `ffprobe` confirms output is 48 kHz stereo PCM WAV with zero metadata tags, UUID filename, `~4 KB` peak JSON generated, atomic write leaves zero `.tmp` orphans, oversized/corrupt files reject cleanly (`413`/`422`), and `GET /api/tracks/{id}/audio` honors `Range: bytes=0-1023` with HTTP `206`, `Accept-Ranges: bytes`, `Content-Range`, and rejects invalid range with `416`. |
| `L3-INT-03` | SSE Event Isolation & Live Delivery | Connect User A and User B to `/api/events/stream`. Enqueue and complete a job for User A via mock worker; assert User A receives `queued` → `claimed` → `running` → `completed` within `1000 ms` and User B receives zero events for User A's job. |
| `L3-INT-04` | Cover, Repaint, Extend & 4-Stem ZIP Flows | Mock worker executes `cover`, `repaint` (creates `candidate` → commit creates immutable child), `extend`, and `stem_split` (uploads 4 WAVs). Verify lineage tree links all versions accurately and `GET /api/tracks/{id}/stems/export.zip` extracts 4 valid non-empty WAVs. |
| `L3-INT-05` | Fair Scheduler, Batch Control, Lease Reaper & GPU Drain | User A submits 10-item bulk batch; User B submits 1 interactive job. Verify worker claims User B's job on next turn (round-robin fairness, `NFR-14`). Kill mock worker mid-job without heartbeat; verify lease reaper returns job to `queued` with `attempt_count=1` after `WORKER_LEASE_SECONDS`. Trigger **Shut Down GPU** during active job; verify worker finishes current upload, receives `command="shutdown"`, and rejects new claims while draining. |
| `L3-INT-06` | Housekeeping Dry-Run Token & Observability | Seed expired temp files, old unstarred tracks, and unused stems. Verify `POST /api/admin/housekeeping/execute` without a valid `dry_run_token` returns `400`/`409`; run `dry-run`, confirm exact byte/count preview, execute with token, confirm files deleted and starred tracks preserved. Check `/healthz`, `/readyz`, `/metrics`, and optional `ASOF_SPOOL_DIR` 3-state event emission (plus no-op when unset). |
| `L3-INFRA-01` | Nginx Split Listener Boundary (`NFR-07`) | Launch Nginx test config; verify public listener (`PUBLIC_WORKER_DOMAIN`) forwards `/api/worker/heartbeat` (`401` without bearer, `200` with bearer) and returns `404` for `/`, `/login`, `/api/tracks`, `/api/admin/*`, and `/metrics`. |
| `L3-PERF-01` | Latency SLO Benchmark (`NFR-13`) | Under 10 concurrent virtual users against staging stack: assert API CRUD `p95 < 150 ms`, audio `206 Range` first-byte `< 200 ms`, peak JSON `< 100 ms`, and warm long-poll worker pickup `< 500 ms`. Verify `queue_wait_ms`, `gpu_infer_ms`, `upload_ms`, and `total_ms` are populated on completed jobs. |

---

## 4. L4 Playwright E2E Suite — Chromium & WebKit Matrix

Every E2E spec below executes against **both `chromium` and `webkit`** projects in Playwright (`playwright.config.ts`) to guarantee cross-browser parity for macOS/iOS Safari and Chromium browsers (`NFR-10`):

| Spec ID | User Journey Verified (Chromium + WebKit) |
|---|---|
| `L4-E2E-01` | **Auth, Mandatory MFA & Recovery:** Login → blocked from `/create` until MFA enrolled → enroll TOTP QR → capture 10 recovery codes → logout → login using a single-use recovery code → verify code cannot be reused → verify `Light \| Dark` theme toggle persists across reload. |
| `L4-E2E-02` | **Create, Draft Autosave & Live Take Feed:** Switch Workspace → compose in `Simple` and `Custom` modes (insert `[Chorus]` chip) → reload browser tab mid-draft and verify draft restores verbatim → submit batch of 2 → watch SSE live status transitions complete → audition track in sticky bottom player → navigate across views verifying uninterrupted playback → open Inspector Drawer & click **Reuse Prompt**. |
| `L4-E2E-03` | **Audio Seed Upload, Cover & Device Handling:** Upload fixture `.wav` in `Seeds & Voices` → verify waveform renders → attach as Cover seed in `Create` and generate → verify output device selector renders on Chromium and OS-default notice renders cleanly on WebKit (no uncaught console errors). |
| `L4-E2E-04` | **Studio Replace Section, A/B Audition, Extend & 4-Stem Mixer:** Open track in `Studio` → drag `[start–end]` brackets → submit `Replace Section` → toggle `A (Original)` vs `B (Candidate)` → commit candidate → trigger `Extend` → trigger `Split Stems` → unlock Web Audio `AudioContext` via user click → toggle stem `M`/`S`/volume sliders → reload page and verify saved mix state persists → download stem ZIP. |
| `L4-E2E-05` | **Library Search/Filter & Bulk Batch Queue:** Filter tracks by Workspace, Starred, and Operation; import valid JSON/CSV batch; pause, resume, and cancel remaining items; confirm completed items remain intact. |
| `L4-E2E-06` | **Stats & Usage + Admin Controls + Dry-Run Cleanup + GPU Shutdown:** Standard user views `Stats & Usage` and is blocked from `/admin`; Admin views global stats, adjusts user quota/feature flag (confirming enforcement on user's next request), exports & verifies audit hash chain, executes **Dry-Run Preview** → confirms cleanup, and clicks **Shut Down GPU** observing `Draining` → `Offline` capsule transition. |
| `L4-E2E-07` | **In-App Help & Wiki + Visual Regression Guard:** Navigate `/wiki`, switch between `User Guide`, `Operations & Deployment`, and `Security & MFA`, verify headings and anchor navigation in Light and Dark themes, and assert zero console errors or horizontal overflow at `1440×900` and `390×844`. |

---

## 5. Security, Prompt Injection & Public-Release Gates

Before any checkpoint merge or v1.0 release tag:
1. **Option C Prompt Injection Gate:** Run the prompt-injection trigger check (`T1`–`T5` manifest gate) against changed files; whenever untrusted user prompt text fed to the Qwen LM planner, uploaded binary media, or Markdown wiki rendering is touched, execute an independent read-only prompt-injection assessment (`pi-defense-specialist` / advisory bundle) prior to final security review.
2. **Independent Security Review:** Invoke `security-review-agent` across all 9 security domains (Auth/MFA, IDOR/RBAC, CSRF/Session, Injection/StruQ, Media Upload/Subprocess, Worker Bearer/TLS, Audit Integrity, Dependency/Supply Chain, Public Repo Privacy).
3. **Negative Security Test Cases (Automated in L1/L3):**
   - Attempt path traversal (`../../.env`) in seed/track/wiki routes → must return `400`/`404`.
   - Attempt shell metacharacters (`$(id); rm -rf /`) in track title, lyrics, and uploaded filename → must never execute and must store safely as inert data.
   - Attempt worker artifact upload using expired lease or wrong `job_id` → must return `403`/`409`.
   - Attempt cross-tenant SSE subscription or track audio Range fetch → must return `404`.

---

## 6. Live Google Colab Ultra L4 Smoke-Test Checklist (`DP-CLAIM` Resolution)

Mocked worker tests in L3/L4 prove VPS protocol correctness but **cannot** certify real GPU inference, CUDA memory fit, or Google Colab runtime teardown. Before tagging v1.0, execute and record evidence for every item below on a live **Google Colab Ultra L4 (24 GB)** runtime:

- [ ] **`L5-COLAB-01` (Resolves `CLAIM-01`, `CLAIM-03`):** Install pinned ACE-Step 1.5 and pinned Demucs (`htdemucs`) cleanly in Colab L4 runtime with zero dependency conflict; verify either direct Hugging Face NVMe SSD download or single-file Drive archive (`COLAB_WEIGHTS_DRIVE_FILE_ID`) + `model-manifest.json` verification.
- [ ] **`L5-COLAB-02` (Resolves `CLAIM-02`):** Execute all four ACE-Step 1.5 task types end-to-end from the VPS UI through the live L4 worker:
  - `text2music` (`Simple` mode using built-in Qwen LM planner, zero external LLM keys)
  - `text2music` (`Custom` mode with `[Verse]`/`[Chorus]` + Exclude Styles + Seed)
  - `cover` (using an uploaded/recorded audio seed)
  - `repaint` (`Studio` Replace Section `[start, end]`) & `extend`
  - Record peak VRAM (`< 24 GB` without OOM), `gpu_infer_ms`, and audible audio quality check.
- [ ] **`L5-COLAB-03` (Resolves `CLAIM-03`):** Run Demucs `htdemucs` 4-stem split immediately after an ACE-Step 1.5 job on the same L4 runtime; verify clean VRAM unload/reload (`torch.cuda.empty_cache()`), all 4 WAV stems uploaded, and synchronized playback in macOS Safari + Chromium.
- [ ] **`L5-COLAB-04` (Resolves `CLAIM-04`):** Verify (a) Headless Colab Auto-Wake (`POST /v1beta/runtimes` + bootstrap upload + SSE `waking` → `online`), (b) idle auto-shutdown after configured timeout (tested with `DEFAULT_IDLE_SHUTDOWN_MINUTES=2`), and (c) both graceful Top Bar **Shut Down GPU** drain (`google.colab.runtime.unassign()`) and admin hard-stop `?force=true` (`DELETE /v1beta/runtimes/{id}`).
