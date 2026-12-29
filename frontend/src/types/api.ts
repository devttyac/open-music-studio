/** Strict TypeScript API contracts aligned 1:1 with backend `oms/schemas.py` & `oms-openapi.json`. */

export type UserRole = 'admin' | 'user';
export type ComposerMode = 'simple' | 'custom';
export type JobType = 'text2music' | 'cover' | 'repaint' | 'extend' | 'stem_split';
export type JobStatus = 'queued' | 'claimed' | 'running' | 'completed' | 'failed' | 'cancelled' | 'dismissed';
export type StemName = 'vocals' | 'drums' | 'bass' | 'other';
export type WorkerStatus = 'online' | 'busy' | 'draining' | 'waking' | 'wake_failed' | 'offline';
export type NavView =
  | 'create'
  | 'studio'
  | 'library'
  | 'seeds'
  | 'batches'
  | 'stats'
  | 'admin'
  | 'wiki';

export interface QuotaOut {
  daily_job_limit: number;
  monthly_job_limit: number;
  max_batch_size: number;
  monthly_cu_budget: number;
  monthly_gpu_minutes_budget: number;
  storage_quota_mb: number;
  can_use_covers: boolean;
  can_use_stems: boolean;
  can_use_batch: boolean;
}

export interface LoginResponse {
  user_id: string;
  email: string;
  display_name: string;
  role: UserRole;
  mfa_enrolled: boolean;
  mfa_verified: boolean;
  must_change_password?: boolean;
  csrf_token: string;
}

export interface MFASetupResponse {
  otpauth_uri: string;
  secret_manual: string;
  issuer: string;
  account_name: string;
}

export interface MFAVerifyResponse {
  mfa_verified: boolean;
  mfa_enrolled: boolean;
  csrf_token?: string | null;
  recovery_codes?: string[] | null;
  remaining_recovery_codes?: number | null;
  warning?: string | null;
}

export interface UserProfileOut {
  id: string;
  email: string;
  display_name: string;
  role: UserRole;
  is_active: boolean;
  mfa_enabled: boolean;
  mfa_verified: boolean;
  must_change_password?: boolean;
  csrf_token?: string | null;
  quota: QuotaOut;
}

export interface PasswordChangeResponse {
  password_changed: boolean;
  csrf_token: string;
}

export interface WorkspaceOut {
  id: string;
  owner_user_id: string;
  name: string;
  description: string | null;
  is_default: boolean;
  created_at: string;
  updated_at: string;
}

export interface ComposerDraftPayload {
  caption: string;
  lyrics: string;
  style_prompt: string;
  exclude_styles: string;
  instrumental: boolean;
  bpm: number | null;
  duration_sec: number;
  seed: number | null;
  batch_size: number;
  parent_seed_id: string | null;
  cover_strength: number | null;
}

export interface ComposerDraftOut {
  workspace_id: string;
  mode: ComposerMode;
  payload: Partial<ComposerDraftPayload>;
  updated_at: string | null;
}

export type VocalTuneKey =
  | 'Auto'
  | 'C'
  | 'C#'
  | 'D'
  | 'D#'
  | 'E'
  | 'F'
  | 'F#'
  | 'G'
  | 'G#'
  | 'A'
  | 'A#'
  | 'B';

export type VocalTuneScale =
  | 'Major'
  | 'Minor'
  | 'Chromatic'
  | 'Pentatonic Major'
  | 'Pentatonic Minor'
  | 'Dorian'
  | 'Mixolydian';

export interface AudioSeedOut {
  id: string;
  owner_user_id: string;
  workspace_id: string | null;
  title: string;
  source_type: 'upload' | 'mic_recording' | 'vocal_tune';
  original_mime: string;
  duration_sec: number;
  size_bytes: number;
  sha256: string;
  created_at: string;
}

export interface VocalTuneSeedRequest {
  key: VocalTuneKey;
  scale: VocalTuneScale;
  retune_speed: number;
  correction_strength: number;
  transpose_semitones: number;
  preserve_formants: boolean;
  title?: string | null;
}

export interface VocalTuneSeedOut extends AudioSeedOut {
  parent_seed_id: string;
  detected_key: string;
  applied_key: string;
  scale: string;
  processing_ms: number;
}

export interface StemChannelState {
  volume: number;
  muted: boolean;
  solo: boolean;
}

export type StemMixState = Record<StemName, StemChannelState>;

export interface TrackStemOut {
  id: string;
  track_id: string;
  stem_name: StemName;
  size_bytes: number;
  last_accessed_at: string;
  created_at: string;
}

export interface TrackLineageNode {
  id: string;
  title: string;
  operation: string;
  status: string;
  parent_track_id: string | null;
  parent_seed_id: string | null;
  created_at: string;
}

export interface TrackOut {
  id: string;
  owner_user_id: string;
  workspace_id: string;
  job_id: string;
  parent_track_id: string | null;
  parent_seed_id: string | null;
  operation: string;
  status: 'ready' | 'candidate' | 'discarded' | 'deleted';
  title: string;
  lyrics: string | null;
  style_prompt: string | null;
  exclude_style: string | null;
  bpm: number | null;
  duration_sec: number;
  seed_value: number | null;
  engine_id: string;
  edit_region_json: {
    start_sec?: number;
    end_sec?: number;
    extend_from_sec?: number;
    applied_key?: string;
    detected_key?: string;
    scale?: string;
    retune_speed?: number;
    correction_strength?: number;
    transpose_semitones?: number;
    preserve_formants?: boolean;
    source_mode?: 'stems_remix' | 'full_track';
    voiced_ratio?: number;
    processing_ms?: number;
  } | null;
  size_bytes: number;
  is_starred: boolean;
  stem_mix_state_json: Partial<StemMixState> | null;
  notes: string | null;
  created_at: string;
  updated_at: string;
}

export interface VocalTuneRequest {
  key: VocalTuneKey;
  scale: VocalTuneScale;
  retune_speed: number;
  correction_strength: number;
  transpose_semitones: number;
  preserve_formants: boolean;
  allow_full_track?: boolean;
  create_candidate?: boolean;
}

export interface VocalTuneTrackOut extends TrackOut {
  detected_key: string;
  applied_key: string;
  scale: string;
  source_mode: 'stems_remix' | 'full_track';
  processing_ms: number;
}

export interface TrackDetailOut extends TrackOut {
  stems: TrackStemOut[];
  lineage: TrackLineageNode[];
}

export interface PeaksPayload {
  version: number;
  bins: number;
  sample_rate: number;
  channels: number;
  duration_sec: number;
  peaks: [number, number][];
}

export interface JobSubmitRequest {
  workspace_id: string;
  job_type?: JobType;
  mode?: ComposerMode;
  engine_id?: string;
  title?: string | null;
  caption?: string;
  lyrics?: string;
  style_prompt?: string;
  exclude_styles?: string;
  instrumental?: boolean;
  bpm?: number | null;
  duration?: number;
  seed?: number | null;
  batch_size?: number;
  parent_track_id?: string | null;
  parent_seed_id?: string | null;
  cover_strength?: number;
  repainting_start?: number | null;
  repainting_end?: number | null;
  extend_from_sec?: number | null;
  force?: boolean;
}

export interface JobOut {
  id: string;
  owner_user_id: string;
  workspace_id: string;
  batch_job_id: string | null;
  job_type: string;
  engine_id: string;
  status: JobStatus;
  priority: number;
  payload_json: Record<string, unknown>;
  attempt_count: number;
  max_attempts: number;
  worker_id: string | null;
  lease_expires_at: string | null;
  error_code: string | null;
  error_message: string | null;
  queue_wait_ms: number | null;
  gpu_infer_ms: number | null;
  upload_ms: number | null;
  total_ms: number | null;
  estimated_cu: number | null;
  created_at: string;
  claimed_at: string | null;
  completed_at: string | null;
}

export interface JobEnqueueResponse {
  batch_job_id: string | null;
  job_ids: string[];
  jobs: JobOut[];
}

export interface BatchItemSpec {
  job_type?: 'text2music' | 'cover' | 'stem_split';
  mode?: ComposerMode;
  title?: string | null;
  caption?: string;
  lyrics?: string;
  style_prompt?: string;
  exclude_styles?: string;
  instrumental?: boolean;
  bpm?: number | null;
  duration?: number;
  seed?: number | null;
  parent_seed_id?: string | null;
  parent_track_id?: string | null;
  cover_strength?: number;
}

export interface BatchCreateRequest {
  workspace_id: string;
  name: string;
  source_format: 'inline' | 'json' | 'csv';
  auto_shutdown_gpu: boolean;
  items?: BatchItemSpec[] | null;
  csv_text?: string | null;
}

export interface BatchJobOut {
  id: string;
  owner_user_id: string;
  workspace_id: string;
  name: string;
  source_format: string;
  status: string;
  total_items: number;
  completed_items: number;
  failed_items: number;
  auto_shutdown_gpu: boolean;
  created_at: string;
  updated_at: string;
}

export interface BatchDetailOut extends BatchJobOut {
  jobs: JobOut[];
}

export interface WorkerTelemetry {
  worker_id: string;
  gpu_model: string;
  status: WorkerStatus;
  busy?: boolean;
  active_job_id?: string | null;
  vram_used_mb: number;
  vram_total_mb: number;
  uptime_sec: number;
  idle_sec: number;
  idle_shutdown_minutes: number;
  auto_shutdown_remaining_sec: number;
  estimated_cu_session: number;
  shutdown_requested: boolean;
  last_seen_at: string;
}

export type WorkerHeartbeatStatus = WorkerTelemetry;

export interface PercentilePair {
  p50: number;
  p95: number;
}

export interface MyStatsOut {
  user_id: string;
  jobs_total: number;
  jobs_by_type: Record<string, number>;
  completed_jobs: number;
  failed_jobs: number;
  success_rate_pct: number;
  tracks_created: number;
  disk_used_bytes: number;
  disk_quota_bytes: number;
  disk_used_mb: number;
  disk_quota_mb: number;
  estimated_cu_today: number;
  estimated_cu_month: number;
  estimated_cu_total: number;
  monthly_cu_budget: number;
  latencies: {
    queue_wait_ms: PercentilePair;
    gpu_infer_ms: PercentilePair;
    upload_ms: PercentilePair;
    total_ms: PercentilePair;
  };
  api_http_latency: {
    p50_ms?: number;
    p95_ms?: number;
    p50?: number;
    p95?: number;
    count?: number;
  };
  workers: WorkerTelemetry[];
}

export interface GlobalStatsOut {
  total_users: number;
  jobs_total: number;
  jobs_queued: number;
  completed_jobs: number;
  failed_jobs: number;
  jobs_by_type: Record<string, number>;
  estimated_cu_month: number;
  estimated_cu_total: number;
  free_disk_bytes: number;
  latencies: MyStatsOut['latencies'];
  api_http_latency: MyStatsOut['api_http_latency'];
  workers: WorkerTelemetry[];
  per_user: Array<{
    user_id: string;
    email: string;
    display_name: string;
    role: string;
    is_active: boolean;
    jobs_total: number;
    completed_jobs: number;
    failed_jobs: number;
    estimated_cu_total: number;
    disk_used_bytes: number;
    storage_quota_mb: number;
  }>;
}

export interface AdminUserOut {
  id: string;
  email: string;
  display_name: string;
  role: UserRole;
  is_active: boolean;
  mfa_required: boolean;
  mfa_enabled: boolean;
  must_change_password?: boolean;
  is_locked?: boolean;
  temp_password?: string | null;
  created_at: string;
  quota: QuotaOut;
}

export interface AdminPasswordResetResponse {
  user_id: string;
  must_change_password: boolean;
  temp_password: string | null;
}

export interface AdminDeleteUserResponse {
  user_id: string;
  deleted: boolean;
  reclaimed_bytes: number;
}

export interface AuditEventOut {
  seq_id: number;
  event_id: string;
  timestamp_utc: string;
  actor_user_id: string | null;
  action: string;
  target_type: string | null;
  target_id: string | null;
  ip_address: string | null;
  correlation_id: string | null;
  metadata_json: Record<string, unknown>;
  prev_hash: string;
  entry_hash: string;
}

export interface AuditVerifyOut {
  valid: boolean;
  checked_count: number;
  broken_seq_id: number | null;
  head_hash?: string;
  reason?: string;
}

export interface RetentionPolicyOut {
  policy_key: 'failed_temp_artifacts' | 'unstarred_tracks' | 'unused_stems' | 'expired_sessions';
  enabled: boolean;
  retention_value: number;
  retention_unit: 'hours' | 'days';
  last_run_at: string | null;
  last_reclaimed_bytes: number;
}

export interface HousekeepingCandidate {
  policy_key: string;
  item_type: string;
  item_id: string;
  rel_id: string;
  size_bytes: number;
}

export interface HousekeepingDryRunOut {
  dry_run: true;
  candidate_count: number;
  reclaimable_bytes: number;
  candidates: HousekeepingCandidate[];
  dry_run_token: string;
  expires_at: string;
}

export interface HousekeepingExecuteOut {
  executed: boolean;
  run_id: string;
  reclaimed_bytes: number;
  deleted_counts: Record<string, number>;
  reclaimed_by_policy: Record<string, number>;
}

export interface WikiPageSummary {
  slug: string;
  title: string;
  available: boolean;
}

export interface WikiPageDetail {
  slug: string;
  title: string;
  markdown: string;
  html: string;
  headings: Array<{ level: number; text: string; id: string }>;
}

export interface TutorialChapterOut {
  scene_id?: string | null;
  title: string;
  start_sec: number;
  end_sec: number;
}

export interface TutorialPresenterOut {
  avatar_id: string;
  voice_id: string;
}

export interface TutorialItemOut {
  slug: string;
  title: string;
  duration_sec: number;
  width: number;
  height: number;
  fps: number;
  chapters: TutorialChapterOut[];
  synthetic_media_disclosure: boolean;
  subject_types: Array<'self' | 'licensed' | 'synthetic'>;
  default_presenter: TutorialPresenterOut;
  video_url: string;
  vtt_url: string | null;
  poster_url: string | null;
}

export interface TutorialsCatalogOut {
  available: boolean;
  generated_at: string | null;
  tutorials: TutorialItemOut[];
}
