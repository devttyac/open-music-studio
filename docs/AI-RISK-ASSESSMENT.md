# Open Music Studio — AI Risk & Impact Assessment (ISO/IEC 42005 Aligned)

**Document Version:** 1.0
**System Classification:** Self-hosted personal and small-team generative audio studio (non-critical, non-regulated creative tooling)
**Deployment Boundary:** Private Tailscale tailnet (`tag:open-music-studio`, TCP `443` only) + outbound-HTTPS ephemeral Google Colab Ultra GPU worker

---

## 1. Intended Use & Out-of-Scope Boundaries

- **Intended Use:** Authorized studio members generate original music (`text2music`), restyle recordings (`cover`), edit sections (`repaint`), extend arrangements (`extend`), and separate 4 stems (`vocals`, `drums`, `bass`, `other`) on self-hosted VPS storage backed by an on-demand Google Colab GPU runtime.
- **Out-of-Scope Uses:** Open Music Studio is **not** designed as a public multi-tenant SaaS, a commercial licensing clearinghouse, or a high-assurance biometric/identity system. Users must not upload third-party voices or copyrighted recordings without legal rights or explicit consent.

---

## 2. AI Risk Register & Controls

| Risk ID | Risk Category | Threat / Failure Scenario | Severity (Pre-Control) | Implemented Controls | Residual Risk & Verification Gate |
|---|---|---|---|---|---|
| `AIR-01` | **Compute & Cost Runaway (CU Blast Radius)** | Stalled job, forgotten notebook, or unhandled exception keeps a Colab Ultra L4/A100 GPU allocated indefinitely, burning Compute Units (CU). | High | 5-layer kill-switch: (1) idle auto-shutdown (`DEFAULT_IDLE_SHUTDOWN_MINUTES=15`), (2) Top Bar **Shut Down GPU** drain (`command="drain"/"shutdown"`), (3) hard per-session `OMS_MAX_SESSION_CU` (default `25.0`) & `OMS_MAX_SESSION_WALL_SECONDS` (default `14400 s`) caps in `oms_worker.py`, (4) `try/finally` `google.colab.runtime.unassign()` in `colab_worker.ipynb` & `oms_bootstrap.py`, (5) VPS admin hard-stop `?force=true` calling `DELETE /v1beta/runtimes/{id}` on Headless Colab. | Low — requires live validation in `L5-COLAB-04` (`TESTING.md`). |
| `AIR-02` | **Prompt Injection Against Built-in Qwen 5Hz-LM Planner** | Untrusted user prompt/lyrics attempt to override LM planner behavior or inject markup/control payloads. | Medium | Backend wraps all user text in StruQ JSON + `<oms_user_data>` XML envelope (`build_struq_envelope`) stripping control chars and delimiter breakout tags. `AceStep15Engine.build_generation_params` reads **strictly** from `payload["struq"]`, prepends `DATA_ONLY_LM_FRAMING`, and fails closed (`MISSING_STRUQ_ENVELOPE`) if unframed flat keys are sent. Zero `shell=True`/`eval`/`exec`. | Low — automated negative tests in CI (`worker/tests/test_worker.py` & `backend/tests/`). |
| `AIR-03` | **Voice & Audio Seed Privacy in Transit & Cloud GPU Runtime** | User microphone recordings or uploaded voice clips leave the VPS when processed by a cloud GPU worker (Colab or Modal) and could linger in temporary files or personal Google Drive. | Medium | Outbound TLS 1.2/1.3 HTTPS only; source audio is normalized and metadata-stripped (`-map_metadata -1`) before storage; worker downloads into ephemeral temp dir wiped in `finally` (`shutil.rmtree`); `oms_bootstrap.py` and Cell 4 scrub `/tmp/oms_job_*` in `finally`; Headless Colab defaults to direct download onto local NVMe SSD (zero Drive access) or an optional single-file archive (`COLAB_WEIGHTS_DRIVE_FILE_ID`) instead of mounting a full personal Drive. User Guide discloses cloud GPU processing explicitly. | Low–Medium (inherent to external cloud GPU compute) — operators handling confidential vocals should run a local GPU worker instead of Colab/Modal. |
| `AIR-04` | **ML Supply Chain & Unsafe Weight Deserialization** | Unpinned upstream git branch (`main`) or poisoned PyTorch pickle checkpoint executes arbitrary code inside GPU VM. | High | `colab_worker.ipynb`, `modal_worker.py`, and `colab_adapter.py` (uploading bundled `/app/worker/oms_worker.py` + hash-locked requirements) enforce fail-closed `^[0-9a-f]{40}$` commit SHA check pinned to `2e59c9d00d62c86ddb3d3b779203a20663f001f7`, set `TORCH_FORCE_WEIGHTS_ONLY_LOAD=1`, prefer `.safetensors`, and enforce `OMS_MODEL_SHA256_MANIFEST` verification (with safe tar path-traversal rejection on optional Drive archive). CI runs `pip-audit`, `npm audit`, CycloneDX SBOM, and Trivy IaC scans. | Low — verify weight digests during `L5-COLAB-01`. |
| `AIR-05` | **Synthetic Audio Provenance & Non-Consensual Voice Cloning** | Users could pass off AI-generated vocals as authentic recordings or clone a third party's voice without consent. | Medium | User Guide & onboarding policy mandate explicit consent for uploaded voices, disclose synthetic provenance, and restrict access to invited, MFA-authenticated tailnet users with tamper-evident audit trails and admin per-user `can_use_covers` feature toggles. | Low (private invited studio scope). |
| `AIR-06` | **Unverified Live GPU Compatibility (`DP-CLAIM`)** | Mocked CI tests cannot prove real CUDA 24 GB L4 memory headroom, ACE-Step + Demucs sequential co-existence, or live `runtime.unassign()` behavior. | Medium | Release gate blocks v1.0 tag until live Colab Ultra L4 smoke tests `L5-COLAB-01` through `L5-COLAB-04` (`TESTING.md` §6) are executed and recorded. | Open until Checkpoint 4 live Colab L4 run completes. |

---

## 3. Release Readiness Gate (`L5-COLAB-01`–`L5-COLAB-04`)

Before tagging v1.0 for public release, the operator must execute and archive evidence for all four live Colab Ultra L4 checks in `TESTING.md` §6:
1. **`L5-COLAB-01`**: Clean install of commit `2e59c9d00d62c86ddb3d3b779203a20663f001f7` + `demucs==4.0.1` + SHA-256 weight manifest generation.
2. **`L5-COLAB-02`**: End-to-end execution of `text2music` (Simple & Custom), `cover`, `repaint`, and `extend` within 24 GB VRAM.
3. **`L5-COLAB-03`**: Sequential `AceStep15Engine` → `DemucsEngine` 4-stem split with clean CUDA cache release and Safari + Chromium synchronized playback.
4. **`L5-COLAB-04`**: Live verification of idle timeout auto-shutdown, manual Top Bar **Shut Down GPU** drain (`google.colab.runtime.unassign()`), and Headless Colab API wake/hard-stop (`POST /v1beta/runtimes` + `DELETE /v1beta/runtimes/{id}`).
