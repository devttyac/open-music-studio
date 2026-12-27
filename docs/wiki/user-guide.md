# Open Music Studio — User Guide

This guide explains how to compose tracks, record or upload audio seeds, edit sections in Studio, mix 4-stem splits, run batch queues, manage Google Colab GPU usage, and understand privacy, provenance, and licensing boundaries.

---

## 1. Getting Started & Workspaces

1. Sign in with your email, password, and 6-digit authenticator code (see **Security & MFA Guide** for first-time enrollment).
2. Select or create a **Workspace** in the Top Bar to organize related songs, drafts, and batch runs.
3. Switch between **Light** and **Dark** studio themes at any time using the Top Bar `Light | Dark` pill. Your preference saves automatically per browser.

---

## 2. Creating Music (`Create` View)

Choose between two composition modes:

### Simple Mode
- Enter a plain-English song description (mood, genre, instrumentation, vocal style).
- Toggle **Instrumental** if you want no vocals, set your target duration, and pick a batch count (`1`–`4` takes).
- Open Music Studio uses ACE-Step 1.5's built-in Qwen 5Hz-LM planner to structure lyrics and arrangement automatically — no external LLM API keys are required.

### Custom Mode
- Write or paste structured lyrics and click quick-insert chips (`[Verse]`, `[Chorus]`, `[Bridge]`, `[Solo]`, `[Intro]`, `[Outro]`) to place tags at your cursor.
- Fill **Style of Music** tags (e.g., `analog synthwave, warm tape, 112 bpm, female vocal`) and **Exclude Styles** (e.g., `heavy metal, distorted bass`).
- Set **BPM**, **Duration**, an explicit **Seed** (or leave blank for random), and **Batch Size (`1`–`4`)**.

### Draft Autosave & Live Take Feed
- Your composer draft autosaves every second per Workspace to both your browser and the server. Closing the tab or switching devices restores your draft automatically.
- Watch queued jobs transition through `queued` → `claimed` → `running` → `completed` live in the Take Feed.
- Click any take to open the **Right Inspector Drawer** to inspect metadata, view the **Lineage Tree**, download `.wav`/`.mp3`, or click **Reuse Prompt / Copy Seed**.

---

## 3. Covers, Uploads & Microphone Recording (`Seeds & Voices`)

Create stylized covers from existing recordings or live microphone takes:

1. Open **Seeds & Voices** (or click **Attach Audio Seed** in `Create`).
2. Either **Upload** an audio file (`.wav`, `.mp3`, `.m4a`, or `.flac`, up to `50 MB` and `8 minutes`) OR click **Record Mic** to capture directly from any connected microphone or USB audio interface.
   - Select your input device from the microphone dropdown and check the live level meter before recording.
   - Open Music Studio normalizes all uploaded and recorded clips server-side to 48 kHz WAV and strips embedded container metadata.
3. Attach the clip in `Create`, adjust cover strength and target style tags, and generate. The resulting track links back to your audio seed in the Lineage Tree.

---

## 4. Editing & Stem Mixing (`Studio` View)

Click **Open in Studio** on any track to enter the editing workbench:

### Replace Section (`Repaint`) & A/B Audition
1. Drag the vermilion `[Start — End]` brackets over the master waveform to highlight the section you want to regenerate (minimum `2.0 s`).
2. Adjust the lyrics or style tags for that region and click **Replace Section**.
3. Once the candidate take finishes, toggle **A (Original)** vs **B (Candidate)** at synchronized playback positions.
4. Click **Commit as New Version** to save the edit as a new child track (your original track stays untouched), or **Discard Candidate**.

### Extend Track
- Set the continuation timestamp (defaults to the end of the track), add continuation lyrics/style cues, and click **Extend Track** to generate an immutable extended version.

### 4-Stem Split & Multitrack Mixer
1. Click **Split Stems (Demucs)** to separate the track into **Vocals**, **Drums**, **Bass**, and **Other**.
2. Use per-stem **Mute (`M`)**, **Solo (`S`)**, and **Volume** sliders for real-time synchronized playback.
3. Your Mute/Solo/Volume settings save automatically per track. Export any individual stem as `.wav` or download all four stems together as a `.zip` archive.

### Audio Output Device Selection
- **Chromium browsers (Chrome, Edge, Brave):** Choose your playback device (USB DAC, studio monitors, headphones) directly in the Sticky Bottom Player output menu.
- **Safari (macOS / iPadOS / iOS):** Safari routes web audio through your OS system output; change output devices in macOS Sound Settings or Control Center.

---

## 5. Batch Jobs Queue

- **Inline Batches:** Generate `1`–`4` takes directly from `Create`.
- **Bulk Batches:** Import a JSON or CSV list of prompts, covers, or stem jobs from the Batch Queue panel.
- Monitor per-item progress, **Pause**, **Resume**, or **Cancel Remaining** queued jobs without affecting completed tracks.
- Enable **Auto-Shut Down GPU When Batch Completes** to release your Colab GPU runtime automatically once the final track uploads.

---

## 6. GPU Worker Status, Auto-Wake & Compute Unit (CU) Protection

Check the Top Bar GPU capsule at any time:
- **Amber Pill (`Waking GPU…`):** When your studio is configured for serverless auto-wake (`SERVERLESS_PROVIDER=colab`, `modal`, or `webhook`), clicking **Generate** or resuming a batch automatically boots a GPU runtime — no manual Colab tab required. Expect a short first-track cold start (~2–4 min on Google Colab; ~15–30 s on Modal); subsequent tracks while warm start right away.
- **Sage Pill (`GPU Ready`):** Worker is connected and listening for jobs.
- **Sand Pill (`CU Telemetry`):** Displays GPU type, estimated session CU burn, and idle auto-shutdown countdown (default `15 minutes`).
- **Vermilion Pill (`Shut Down GPU`):** Click when you finish a session to drain the active job cleanly and shut down the worker runtime (on Headless Colab Auto-Wake, admins can also trigger a hard-stop via `?force=true` to release a stalled runtime immediately).

---

## 7. Privacy, AI Provenance, Licensing & Responsible Use

- **Intended Deployment Boundary:** Open Music Studio is designed for private personal and invited small-team creative workflows behind a scoped Tailscale tailnet — not as a public multi-tenant service.
- **Outbound Cloud GPU Processing Disclosure (Colab / Modal):** When your studio uses a cloud GPU worker (Google Colab Auto-Wake, manual Colab notebook, or Modal serverless GPU), your job prompts, lyrics, and attached audio seeds/voice clips are transmitted over TLS HTTPS to your operator's active cloud GPU VM for inference. Temporary job directories on the GPU VM are deleted immediately after each job (`finally` cleanup) and on runtime teardown. Do not submit confidential or legally restricted voice recordings if your studio uses cloud GPU compute rather than a local NVIDIA CUDA GPU worker.
- **Voice-Cloning & Recording Consent:** Upload or record only voices, instruments, and audio recordings that you own or have explicit written consent to process and transform. Do not impersonate real individuals without permission.
- **Synthetic-Audio Provenance:** Tracks produced by Open Music Studio are AI-generated synthetic audio (`engine_id` and generation metadata are retained in each track's Inspector record). Clearly label or disclose synthetic origin when sharing or publishing outputs.
- **Upstream Open-Source Model Licenses:** Audio synthesis and stem separation rely on third-party open-source models — **ACE-Step 1.5** (with its bundled **Qwen 5Hz-LM** planner) and **Demucs (`htdemucs`)** (see `docs/SBOM-ML-BOM.md`). Review each upstream model's license and model card terms before commercial distribution of generated audio.

---

## Actions & `/` Slash-Command Palette

Press **`/`** (outside text inputs), **`Cmd+K` / `Ctrl+K`**, or click **Actions `/`** in the Top Bar to open the context-aware command palette.

- **Keyboard navigation:** Type to filter commands, press `↑`/`↓` to move, `Enter` to run, and `Esc` to close.
- **Pin favorites:** Click the pin icon beside any command to keep it as a one-click button in the Studio workbench bar (saved locally in your browser).
- **Available slash commands:** `/reverse`, `/midi`, `/tune`, `/cover`, `/repaint`, `/extend`, `/stems`, `/download`, `/create`, `/batch`, `/library`, `/seeds`, and `/wiki`.

### Vocal Tune (`/tune`, `$0` GPU)
Pitch-correct vocals locally on the Studio CPU (`oms-dsp-vocal-tune`, `$0` GPU) without sending audio to a GPU worker:

- **Studio Workflow (Stem-Aware Auto-Remix & Solo Vocal Mode):**
  - When a track already has **4 separated stems** (`vocals`, `drums`, `bass`, `other`), **Vocal Tune** automatically tunes only the `vocals` stem and remixes it cleanly with the backing stems and peak limiting.
  - On full mixes without separated stems, the server returns `409 STEMS_REQUIRED` so backing instruments are not distorted. Click **Separate 4 Stems** first, or check **Direct Full-Track Tuning (Solo Vocal / Acapella)** if the track is an isolated vocal clip.
  - Configure **Key** (`Auto` or `C`–`B`), **Scale** (`Major`, `Minor`, `Chromatic`, `Pentatonic Major`, `Pentatonic Minor`, `Dorian`, `Mixolydian`), **Retune Speed** (`Hard` instant snap to `Natural` vibrato-preserving glide), **Correction Strength** (`0–100%`), **Transpose** (`-12` to `+12` semitones), and **Preserve Formants** (enabled by default to keep natural vocal timbre).
  - Submissions create a non-destructive candidate track for **A · Original** vs **B · Candidate** audition in Studio. Click **Commit Candidate** to promote it or **Discard Candidate** to leave the original track unchanged.
- **Seeds & Voices Workflow (Tuned Cover Seeds):**
  - Click **Tune** on any row in **Saved Audio Seeds** to open inline Vocal Tune controls, create a non-destructive tuned seed (`source_type: vocal_tune`), preview it immediately, and click **Use as Cover Seed** to feed the pitch-corrected vocal into `Create`.

### Reverse Audio (`/reverse`)
Creates a frame-accurate reversed copy of any owned ready PCM WAV track directly on the Studio server (`$0` GPU, streamed in 64 KB chunks). The reversed track is linked to its parent in track lineage, counts against your storage quota, and logs `track.reversed` to the audit trail.

### Audio-to-MIDI (`/midi`)
Exports a downloadable Standard MIDI File (`.mid`, SMF Type 0) from any owned ready track or stem (`POST /api/tracks/{track_id}/midi`, optional API-only `?stem=vocals|drums|bass|other`). Uses **Spotify Basic Pitch (ONNX)** automatically when `basic-pitch` is installed in the runtime, and otherwise falls back to the built-in zero-dependency CPU pitch/onset tracker (`oms-cpu-pitch-v1`).

