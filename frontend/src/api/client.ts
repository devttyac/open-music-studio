/** Typed Open Music Studio API client with credentials:'include', x-csrf-token, and SSE live subscriber. */

import type {
  AdminDeleteUserResponse,
  AdminPasswordResetResponse,
  AdminUserOut,
  AudioSeedOut,
  AuditEventOut,
  AuditVerifyOut,
  BatchCreateRequest,
  BatchDetailOut,
  BatchJobOut,
  ComposerDraftOut,
  ComposerDraftPayload,
  ComposerMode,
  GlobalStatsOut,
  HousekeepingDryRunOut,
  HousekeepingExecuteOut,
  JobEnqueueResponse,
  JobOut,
  JobSubmitRequest,
  LoginResponse,
  MFASetupResponse,
  MFAVerifyResponse,
  MyStatsOut,
  PasswordChangeResponse,
  PeaksPayload,
  QuotaOut,
  RetentionPolicyOut,
  StemMixState,
  StemName,
  TrackDetailOut,
  TrackOut,
  TutorialsCatalogOut,
  UserProfileOut,
  UserRole,
  VocalTuneRequest,
  VocalTuneSeedOut,
  VocalTuneSeedRequest,
  VocalTuneTrackOut,
  WikiPageDetail,
  WikiPageSummary,
  WorkspaceOut,
} from '../types/api';

const CSRF_STORAGE_KEY = 'oms-csrf-token';
const DRAFT_KEY_PREFIX = 'oms-draft-';
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

let memoryCsrfToken: string | null = null;

export function clearComposerDraftStorage(): void {
  const purge = (storage: Storage | undefined) => {
    if (!storage) return;
    const toRemove: string[] = [];
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      if (key && key.startsWith(DRAFT_KEY_PREFIX)) {
        toRemove.push(key);
      }
    }
    for (const key of toRemove) {
      storage.removeItem(key);
    }
  };
  try {
    purge(window.sessionStorage);
  } catch {
    // Ignore restricted storage
  }
  try {
    purge(window.localStorage);
  } catch {
    // Ignore restricted storage
  }
}

export function getCsrfToken(): string | null {
  if (memoryCsrfToken) return memoryCsrfToken;
  try {
    const fromSession = window.sessionStorage.getItem(CSRF_STORAGE_KEY);
    if (fromSession) {
      memoryCsrfToken = fromSession;
      return fromSession;
    }
  } catch {
    // Ignore restricted storage
  }
  return null;
}

export function setCsrfToken(token: string | null): void {
  memoryCsrfToken = token;
  try {
    if (token) {
      window.sessionStorage.setItem(CSRF_STORAGE_KEY, token);
    } else {
      window.sessionStorage.removeItem(CSRF_STORAGE_KEY);
    }
  } catch {
    // Ignore restricted storage
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly detail: unknown;

  constructor(status: number, message: string, code: string | null = null, detail: unknown = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

function parseErrorPayload(status: number, raw: unknown): ApiError {
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>;
    const detail = obj.detail ?? obj;
    if (typeof detail === 'string') {
      return new ApiError(status, detail, null, detail);
    }
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((d) => {
          if (d && typeof d === 'object') {
            const item = d as Record<string, unknown>;
            const loc = Array.isArray(item.loc) ? item.loc.slice(1).join('.') : '';
            const msg = typeof item.msg === 'string' ? item.msg : JSON.stringify(item);
            return loc ? `${loc}: ${msg}` : msg;
          }
          return String(d);
        })
        .join('; ');
      return new ApiError(status, msgs || `Validation error (${status})`, 'VALIDATION_ERROR', detail);
    }
    if (detail && typeof detail === 'object') {
      const dObj = detail as Record<string, unknown>;
      const code = typeof dObj.code === 'string' ? dObj.code : null;
      const msg =
        typeof dObj.message === 'string'
          ? dObj.message
          : typeof dObj.detail === 'string'
            ? dObj.detail
            : `Request failed (${status})`;
      return new ApiError(status, msg, code, detail);
    }
  }
  return new ApiError(status, `Request failed with status ${status}`, null, raw);
}

let unauthorizedListener: ((err: ApiError) => void) | null = null;

export function setUnauthorizedHandler(fn: ((err: ApiError) => void) | null): void {
  unauthorizedListener = fn;
}

export async function apiRequest<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    formData?: FormData;
    headers?: Record<string, string>;
    signal?: AbortSignal;
    skipUnauthorizedHook?: boolean;
  } = {},
): Promise<T> {
  const method = (options.method || 'GET').toUpperCase();
  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...(options.headers || {}),
  };

  if (MUTATING_METHODS.has(method)) {
    const csrf = getCsrfToken();
    if (csrf) {
      headers['x-csrf-token'] = csrf;
    }
  }

  let fetchBody: BodyInit | undefined;
  if (options.formData) {
    fetchBody = options.formData;
  } else if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    fetchBody = JSON.stringify(options.body);
  }

  const response = await fetch(path, {
    method,
    credentials: 'include',
    headers,
    body: fetchBody,
    signal: options.signal,
  });

  if (response.status === 204) {
    return undefined as T;
  }

  const contentType = response.headers.get('content-type') || '';
  const isJson = contentType.includes('application/json');
  const parsed: unknown = isJson ? await response.json().catch(() => null) : await response.text().catch(() => '');

  if (!response.ok) {
    const err = parseErrorPayload(response.status, parsed);
    if (response.status === 401 && !options.skipUnauthorizedHook) {
      setCsrfToken(null);
      clearComposerDraftStorage();
      unauthorizedListener?.(err);
    }
    throw err;
  }

  return parsed as T;
}

function buildQuery(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') {
      sp.set(k, String(v));
    }
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : '';
}

// ---------------------------------------------------------------------------
// Auth & MFA
// ---------------------------------------------------------------------------

export const api = {
  auth: {
    async login(email: string, password: string): Promise<LoginResponse> {
      const res = await apiRequest<LoginResponse>('/api/auth/login', {
        method: 'POST',
        body: { email, password },
        skipUnauthorizedHook: true,
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },

    async logout(): Promise<void> {
      try {
        await apiRequest<{ status: string }>('/api/auth/logout', {
          method: 'POST',
          skipUnauthorizedHook: true,
        });
      } finally {
        setCsrfToken(null);
        clearComposerDraftStorage();
      }
    },

    async me(): Promise<UserProfileOut> {
      const res = await apiRequest<UserProfileOut>('/api/auth/me', {
        skipUnauthorizedHook: true,
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },

    setupMfa(): Promise<MFASetupResponse> {
      return apiRequest<MFASetupResponse>('/api/auth/mfa/setup', { method: 'POST' });
    },

    async verifyEnrollMfa(code: string): Promise<MFAVerifyResponse> {
      const res = await apiRequest<MFAVerifyResponse>('/api/auth/mfa/verify-enroll', {
        method: 'POST',
        body: { code },
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },

    async verifyMfa(code: string): Promise<MFAVerifyResponse> {
      const res = await apiRequest<MFAVerifyResponse>('/api/auth/mfa/verify', {
        method: 'POST',
        body: { code },
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },

    async verifyRecoveryCode(recoveryCode: string): Promise<MFAVerifyResponse> {
      const res = await apiRequest<MFAVerifyResponse>('/api/auth/mfa/recovery', {
        method: 'POST',
        body: { recovery_code: recoveryCode },
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },

    regenerateRecoveryCodes(password: string, totpCode: string): Promise<{ recovery_codes: string[] }> {
      return apiRequest<{ recovery_codes: string[] }>('/api/auth/mfa/recovery-codes/regenerate', {
        method: 'POST',
        body: { password, totp_code: totpCode },
      });
    },

    async changePassword(
      currentPassword: string,
      newPassword: string,
      totpCode?: string,
    ): Promise<PasswordChangeResponse> {
      const body: { current_password: string; new_password: string; totp_code?: string } = {
        current_password: currentPassword,
        new_password: newPassword,
      };
      if (totpCode && totpCode.trim()) {
        body.totp_code = totpCode.trim();
      }
      const res = await apiRequest<PasswordChangeResponse>('/api/auth/password/change', {
        method: 'POST',
        body,
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },

    startMfaRotate(password: string, totpCode: string): Promise<MFASetupResponse> {
      return apiRequest<MFASetupResponse>('/api/auth/mfa/rotate/start', {
        method: 'POST',
        body: { password, totp_code: totpCode },
      });
    },

    async confirmMfaRotate(newTotpCode: string): Promise<MFAVerifyResponse> {
      const res = await apiRequest<MFAVerifyResponse>('/api/auth/mfa/rotate/confirm', {
        method: 'POST',
        body: { new_totp_code: newTotpCode },
      });
      if (res.csrf_token) {
        setCsrfToken(res.csrf_token);
      }
      return res;
    },
  },

  // -------------------------------------------------------------------------
  // Workspaces & Composer Drafts
  // -------------------------------------------------------------------------

  workspaces: {
    list(): Promise<WorkspaceOut[]> {
      return apiRequest<WorkspaceOut[]>('/api/workspaces');
    },
    create(name: string, description?: string): Promise<WorkspaceOut> {
      return apiRequest<WorkspaceOut>('/api/workspaces', {
        method: 'POST',
        body: { name, description: description || null },
      });
    },
    update(workspaceId: string, body: { name?: string; description?: string }): Promise<WorkspaceOut> {
      return apiRequest<WorkspaceOut>(`/api/workspaces/${encodeURIComponent(workspaceId)}`, {
        method: 'PATCH',
        body,
      });
    },
    delete(workspaceId: string): Promise<void> {
      return apiRequest<void>(`/api/workspaces/${encodeURIComponent(workspaceId)}`, {
        method: 'DELETE',
      });
    },
    getDraft(workspaceId: string): Promise<ComposerDraftOut> {
      return apiRequest<ComposerDraftOut>(`/api/workspaces/${encodeURIComponent(workspaceId)}/draft`);
    },
    putDraft(
      workspaceId: string,
      mode: ComposerMode,
      payload: ComposerDraftPayload,
    ): Promise<ComposerDraftOut> {
      return apiRequest<ComposerDraftOut>(`/api/workspaces/${encodeURIComponent(workspaceId)}/draft`, {
        method: 'PUT',
        body: { mode, payload },
      });
    },
  },

  // -------------------------------------------------------------------------
  // Audio Seeds
  // -------------------------------------------------------------------------

  seeds: {
    list(workspaceId?: string): Promise<AudioSeedOut[]> {
      return apiRequest<AudioSeedOut[]>(`/api/seeds${buildQuery({ workspace_id: workspaceId })}`);
    },
    upload(params: {
      file: Blob;
      filename: string;
      title?: string;
      workspaceId?: string;
      sourceType: 'upload' | 'mic_recording';
    }): Promise<AudioSeedOut> {
      const fd = new FormData();
      fd.append('file', params.file, params.filename);
      if (params.title) fd.append('title', params.title);
      if (params.workspaceId) fd.append('workspace_id', params.workspaceId);
      fd.append('source_type', params.sourceType);
      return apiRequest<AudioSeedOut>('/api/seeds', { method: 'POST', formData: fd });
    },
    update(seedId: string, body: { title?: string; workspace_id?: string }): Promise<AudioSeedOut> {
      return apiRequest<AudioSeedOut>(`/api/seeds/${encodeURIComponent(seedId)}`, {
        method: 'PATCH',
        body,
      });
    },
    delete(seedId: string): Promise<void> {
      return apiRequest<void>(`/api/seeds/${encodeURIComponent(seedId)}`, { method: 'DELETE' });
    },
    audioUrl(seedId: string): string {
      return `/api/seeds/${encodeURIComponent(seedId)}/audio`;
    },
    peaks(seedId: string): Promise<PeaksPayload> {
      return apiRequest<PeaksPayload>(`/api/seeds/${encodeURIComponent(seedId)}/peaks`);
    },
    vocalTune(seedId: string, body: VocalTuneSeedRequest): Promise<VocalTuneSeedOut> {
      return apiRequest<VocalTuneSeedOut>(`/api/seeds/${encodeURIComponent(seedId)}/vocal-tune`, {
        method: 'POST',
        body,
      });
    },
  },

  // -------------------------------------------------------------------------
  // Tracks & Stems
  // -------------------------------------------------------------------------

  tracks: {
    list(params?: {
      workspace_id?: string;
      q?: string;
      starred?: boolean;
      operation?: string;
      has_stems?: boolean;
      include_candidates?: boolean;
      sort?: 'created_desc' | 'created_asc' | 'title_asc';
      limit?: number;
      offset?: number;
    }): Promise<TrackOut[]> {
      return apiRequest<TrackOut[]>(`/api/tracks${buildQuery(params || {})}`);
    },
    get(trackId: string): Promise<TrackDetailOut> {
      return apiRequest<TrackDetailOut>(`/api/tracks/${encodeURIComponent(trackId)}`);
    },
    update(
      trackId: string,
      body: {
        title?: string;
        is_starred?: boolean;
        workspace_id?: string;
        notes?: string;
        stem_mix_state?: StemMixState;
      },
    ): Promise<TrackOut> {
      return apiRequest<TrackOut>(`/api/tracks/${encodeURIComponent(trackId)}`, {
        method: 'PATCH',
        body,
      });
    },
    putMixState(trackId: string, mixState: StemMixState): Promise<TrackOut> {
      return apiRequest<TrackOut>(`/api/tracks/${encodeURIComponent(trackId)}/mix-state`, {
        method: 'PUT',
        body: mixState,
      });
    },
    delete(trackId: string): Promise<void> {
      return apiRequest<void>(`/api/tracks/${encodeURIComponent(trackId)}`, { method: 'DELETE' });
    },
    audioUrl(trackId: string, format: 'wav' | 'mp3' = 'wav'): string {
      return `/api/tracks/${encodeURIComponent(trackId)}/audio?format=${format}`;
    },
    peaks(trackId: string): Promise<PeaksPayload> {
      return apiRequest<PeaksPayload>(`/api/tracks/${encodeURIComponent(trackId)}/peaks`);
    },
    repaint(
      trackId: string,
      body: {
        start_sec: number;
        end_sec: number;
        lyrics: string;
        style_prompt: string;
        exclude_styles?: string;
        seed?: number | null;
      },
    ): Promise<JobOut> {
      return apiRequest<JobOut>(`/api/tracks/${encodeURIComponent(trackId)}/repaint`, {
        method: 'POST',
        body,
      });
    },
    commitCandidate(candidateTrackId: string): Promise<TrackOut> {
      return apiRequest<TrackOut>(`/api/tracks/${encodeURIComponent(candidateTrackId)}/commit-candidate`, {
        method: 'POST',
      });
    },
    discardCandidate(candidateTrackId: string): Promise<TrackOut> {
      return apiRequest<TrackOut>(`/api/tracks/${encodeURIComponent(candidateTrackId)}/discard-candidate`, {
        method: 'POST',
      });
    },
    extend(
      trackId: string,
      body: {
        extend_from_sec?: number | null;
        duration: number;
        lyrics: string;
        style_prompt: string;
        exclude_styles?: string;
        seed?: number | null;
      },
    ): Promise<JobOut> {
      return apiRequest<JobOut>(`/api/tracks/${encodeURIComponent(trackId)}/extend`, {
        method: 'POST',
        body,
      });
    },
    requestStems(trackId: string, force = false): Promise<JobOut> {
      return apiRequest<JobOut>(`/api/tracks/${encodeURIComponent(trackId)}/stems`, {
        method: 'POST',
        body: { force },
      });
    },
    stemAudioUrl(trackId: string, stem: StemName): string {
      return `/api/tracks/${encodeURIComponent(trackId)}/stems/${encodeURIComponent(stem)}/audio`;
    },
    stemsZipUrl(trackId: string): string {
      return `/api/tracks/${encodeURIComponent(trackId)}/stems/export.zip`;
    },
    reverse(trackId: string): Promise<TrackOut> {
      return apiRequest<TrackOut>(`/api/tracks/${encodeURIComponent(trackId)}/reverse`, {
        method: 'POST',
      });
    },
    vocalTune(trackId: string, body: VocalTuneRequest): Promise<VocalTuneTrackOut> {
      return apiRequest<VocalTuneTrackOut>(`/api/tracks/${encodeURIComponent(trackId)}/vocal-tune`, {
        method: 'POST',
        body,
      });
    },
    async exportMidi(
      trackId: string,
      stem?: StemName,
    ): Promise<{ blob: Blob; filename: string; engine: string; notes: number }> {
      const qs = stem ? `?stem=${encodeURIComponent(stem)}` : '';
      const headers: Record<string, string> = {};
      const csrf = getCsrfToken();
      if (csrf) {
        headers['x-csrf-token'] = csrf;
      }
      const response = await fetch(`/api/tracks/${encodeURIComponent(trackId)}/midi${qs}`, {
        method: 'POST',
        credentials: 'include',
        headers,
      });
      if (!response.ok) {
        const contentType = response.headers.get('content-type') || '';
        const parsed: unknown = contentType.includes('application/json')
          ? await response.json().catch(() => null)
          : await response.text().catch(() => '');
        const err = parseErrorPayload(response.status, parsed);
        if (response.status === 401) {
          setCsrfToken(null);
          clearComposerDraftStorage();
          unauthorizedListener?.(err);
        }
        throw err;
      }
      const blob = await response.blob();
      const engine = response.headers.get('x-oms-midi-engine') || 'oms-cpu-pitch-v1';
      const notesRaw = Number.parseInt(response.headers.get('x-oms-midi-notes') || '0', 10);
      const safeSuffix = stem ? `-${stem}` : '';
      return {
        blob,
        filename: `track-${trackId}${safeSuffix}.mid`,
        engine,
        notes: Number.isFinite(notesRaw) ? notesRaw : 0,
      };
    },
  },

  // -------------------------------------------------------------------------
  // Jobs & Worker Shutdown Control
  // -------------------------------------------------------------------------

  jobs: {
    generate(body: JobSubmitRequest): Promise<JobEnqueueResponse> {
      return apiRequest<JobEnqueueResponse>('/api/jobs/generate', {
        method: 'POST',
        body,
      });
    },
    list(params?: { workspace_id?: string; status?: string; limit?: number }): Promise<JobOut[]> {
      return apiRequest<JobOut[]>(`/api/jobs${buildQuery(params || {})}`);
    },
    get(jobId: string): Promise<JobOut> {
      return apiRequest<JobOut>(`/api/jobs/${encodeURIComponent(jobId)}`);
    },
    cancel(jobId: string): Promise<JobOut> {
      return apiRequest<JobOut>(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
    },
    dismiss(jobId: string): Promise<JobOut> {
      return apiRequest<JobOut>(`/api/jobs/${encodeURIComponent(jobId)}/dismiss`, { method: 'POST' });
    },
    dismissFailed(workspaceId?: string): Promise<{ dismissed_count: number }> {
      return apiRequest<{ dismissed_count: number }>(
        `/api/jobs/dismiss-failed${buildQuery({ workspace_id: workspaceId })}`,
        { method: 'POST' },
      );
    },
  },

  workerControl: {
    wake(): Promise<{ triggered: boolean; status: string; provider: string; detail: string }> {
      return apiRequest<{ triggered: boolean; status: string; provider: string; detail: string }>(
        '/api/worker-control/wake',
        { method: 'POST' },
      );
    },
    shutdown(workerId?: string): Promise<{ status: string; workers: string[] }> {
      return apiRequest<{ status: string; workers: string[] }>(
        `/api/worker-control/shutdown${buildQuery({ worker_id: workerId })}`,
        { method: 'POST' },
      );
    },
  },

  // -------------------------------------------------------------------------
  // Batches
  // -------------------------------------------------------------------------

  batches: {
    list(workspaceId?: string): Promise<BatchJobOut[]> {
      return apiRequest<BatchJobOut[]>(`/api/batches${buildQuery({ workspace_id: workspaceId })}`);
    },
    create(body: BatchCreateRequest): Promise<BatchDetailOut> {
      return apiRequest<BatchDetailOut>('/api/batches', { method: 'POST', body });
    },
    get(batchId: string): Promise<BatchDetailOut> {
      return apiRequest<BatchDetailOut>(`/api/batches/${encodeURIComponent(batchId)}`);
    },
    pause(batchId: string): Promise<BatchJobOut> {
      return apiRequest<BatchJobOut>(`/api/batches/${encodeURIComponent(batchId)}/pause`, {
        method: 'POST',
      });
    },
    resume(batchId: string): Promise<BatchJobOut> {
      return apiRequest<BatchJobOut>(`/api/batches/${encodeURIComponent(batchId)}/resume`, {
        method: 'POST',
      });
    },
    cancelRemaining(batchId: string): Promise<BatchJobOut> {
      return apiRequest<BatchJobOut>(`/api/batches/${encodeURIComponent(batchId)}/cancel-remaining`, {
        method: 'POST',
      });
    },
  },

  // -------------------------------------------------------------------------
  // Stats
  // -------------------------------------------------------------------------

  stats: {
    me(): Promise<MyStatsOut> {
      return apiRequest<MyStatsOut>('/api/stats/me');
    },
    global(): Promise<GlobalStatsOut> {
      return apiRequest<GlobalStatsOut>('/api/stats/global');
    },
  },

  // -------------------------------------------------------------------------
  // Admin
  // -------------------------------------------------------------------------

  admin: {
    listUsers(): Promise<AdminUserOut[]> {
      return apiRequest<AdminUserOut[]>('/api/admin/users');
    },
    createUser(body: {
      email: string;
      display_name: string;
      role: UserRole;
      password?: string;
      generate_temp_password?: boolean;
    }): Promise<AdminUserOut & { temp_password?: string | null }> {
      return apiRequest<AdminUserOut & { temp_password?: string | null }>('/api/admin/users', {
        method: 'POST',
        body,
      });
    },
    updateUser(
      userId: string,
      body: { display_name?: string; role?: UserRole; is_active?: boolean; password?: string },
    ): Promise<AdminUserOut> {
      return apiRequest<AdminUserOut>(`/api/admin/users/${encodeURIComponent(userId)}`, {
        method: 'PATCH',
        body,
      });
    },
    resetPassword(
      userId: string,
      body: { password?: string; generate_temp_password?: boolean },
    ): Promise<AdminPasswordResetResponse> {
      return apiRequest<AdminPasswordResetResponse>(
        `/api/admin/users/${encodeURIComponent(userId)}/reset-password`,
        { method: 'POST', body },
      );
    },
    unlockUser(userId: string): Promise<{ user_id: string; is_locked: boolean }> {
      return apiRequest<{ user_id: string; is_locked: boolean }>(
        `/api/admin/users/${encodeURIComponent(userId)}/unlock`,
        { method: 'POST' },
      );
    },
    deleteUser(userId: string): Promise<AdminDeleteUserResponse> {
      return apiRequest<AdminDeleteUserResponse>(
        `/api/admin/users/${encodeURIComponent(userId)}`,
        { method: 'DELETE' },
      );
    },
    disableUser(userId: string): Promise<{ user_id: string; is_active: boolean }> {
      return apiRequest(`/api/admin/users/${encodeURIComponent(userId)}/disable`, { method: 'POST' });
    },
    enableUser(userId: string): Promise<{ user_id: string; is_active: boolean }> {
      return apiRequest(`/api/admin/users/${encodeURIComponent(userId)}/enable`, { method: 'POST' });
    },
    resetMfa(userId: string): Promise<{ user_id: string; mfa_enabled: boolean }> {
      return apiRequest(`/api/admin/users/${encodeURIComponent(userId)}/reset-mfa`, { method: 'POST' });
    },
    updateQuota(userId: string, body: Partial<QuotaOut>): Promise<QuotaOut> {
      return apiRequest<QuotaOut>(`/api/admin/users/${encodeURIComponent(userId)}/quota`, {
        method: 'PATCH',
        body,
      });
    },
    listAudit(params?: {
      action?: string;
      actor_user_id?: string;
      limit?: number;
      offset?: number;
    }): Promise<AuditEventOut[]> {
      return apiRequest<AuditEventOut[]>(`/api/admin/audit${buildQuery(params || {})}`);
    },
    auditExportUrl(format: 'jsonl' | 'csv', params?: { action?: string; actor_user_id?: string }): string {
      return `/api/admin/audit/export${buildQuery({ format, ...(params || {}) })}`;
    },
    verifyAudit(): Promise<AuditVerifyOut> {
      return apiRequest<AuditVerifyOut>('/api/admin/audit/verify', { method: 'POST' });
    },
    listRetentionPolicies(): Promise<RetentionPolicyOut[]> {
      return apiRequest<RetentionPolicyOut[]>('/api/admin/retention-policies');
    },
    updateRetentionPolicy(
      policyKey: RetentionPolicyOut['policy_key'],
      body: { enabled?: boolean; retention_value?: number; retention_unit?: 'hours' | 'days' },
    ): Promise<RetentionPolicyOut> {
      return apiRequest<RetentionPolicyOut>(
        `/api/admin/retention-policies/${encodeURIComponent(policyKey)}`,
        { method: 'PUT', body },
      );
    },
    housekeepingDryRun(): Promise<HousekeepingDryRunOut> {
      return apiRequest<HousekeepingDryRunOut>('/api/admin/housekeeping/dry-run', { method: 'POST' });
    },
    housekeepingExecute(dryRunToken: string): Promise<HousekeepingExecuteOut> {
      return apiRequest<HousekeepingExecuteOut>('/api/admin/housekeeping/execute', {
        method: 'POST',
        body: { dry_run_token: dryRunToken },
      });
    },
    shutdownWorker(workerId?: string): Promise<{ status: string; workers: string[] }> {
      return apiRequest(
        `/api/admin/worker/shutdown${buildQuery({ worker_id: workerId })}`,
        { method: 'POST' },
      );
    },
  },

  // -------------------------------------------------------------------------
  // Wiki
  // -------------------------------------------------------------------------

  wiki: {
    list(): Promise<WikiPageSummary[]> {
      return apiRequest<WikiPageSummary[]>('/api/wiki');
    },
    get(slug: string): Promise<WikiPageDetail> {
      return apiRequest<WikiPageDetail>(`/api/wiki/${encodeURIComponent(slug)}`);
    },
  },

  // -------------------------------------------------------------------------
  // Video Tutorials
  // -------------------------------------------------------------------------

  tutorials: {
    list(): Promise<TutorialsCatalogOut> {
      return apiRequest<TutorialsCatalogOut>('/api/tutorials');
    },
    videoUrl(slug: string): string {
      return `/api/tutorials/${encodeURIComponent(slug)}/video`;
    },
    captionsUrl(slug: string): string {
      return `/api/tutorials/${encodeURIComponent(slug)}/captions.vtt`;
    },
    posterUrl(slug: string): string {
      return `/api/tutorials/${encodeURIComponent(slug)}/poster`;
    },
  },
};

const _TUTORIAL_UNSAFE_CHARS_RE =
  /[\u0000-\u001F\u007F-\u009F\u0085\u200B-\u200F\u2028-\u202E\u2066-\u2069\uFEFF\u{E0000}-\u{E007F}\p{Cf}]/gu;

export function safeExactTutorialUrl(raw: unknown, expected: string): string {
  return typeof raw === 'string' && raw === expected ? raw : expected;
}

export function sanitizeTutorialDisplayText(raw: unknown): string {
  if (typeof raw !== 'string') return '';
  return raw.replace(_TUTORIAL_UNSAFE_CHARS_RE, '').trim();
}

// ---------------------------------------------------------------------------
// SSE Subscriber (/api/events) with automatic reconnect backoff
// ---------------------------------------------------------------------------

export interface StudioEventHandlers {
  onJobUpdate?: (payload: Record<string, unknown>) => void;
  onBatchUpdate?: (payload: Record<string, unknown>) => void;
  onWorkerStatus?: (payload: Record<string, unknown>) => void;
  onConnectionChange?: (connected: boolean) => void;
}

export function subscribeStudioEvents(handlers: StudioEventHandlers): () => void {
  let closed = false;
  let es: EventSource | null = null;
  let retryTimer: number | null = null;
  let backoffMs = 1500;

  const connect = () => {
    if (closed || typeof EventSource === 'undefined') return;
    try {
      es = new EventSource('/api/events', { withCredentials: true });
    } catch {
      handlers.onConnectionChange?.(false);
      return;
    }

    es.addEventListener('connected', () => {
      backoffMs = 1500;
      handlers.onConnectionChange?.(true);
    });

    es.addEventListener('job_update', (ev) => {
      try {
        handlers.onJobUpdate?.(JSON.parse((ev as MessageEvent).data));
      } catch {
        // Ignore malformed event payload
      }
    });

    es.addEventListener('batch_update', (ev) => {
      try {
        handlers.onBatchUpdate?.(JSON.parse((ev as MessageEvent).data));
      } catch {
        // Ignore malformed event payload
      }
    });

    const handleWorkerEvent = (ev: Event) => {
      try {
        handlers.onWorkerStatus?.(JSON.parse((ev as MessageEvent).data));
      } catch {
        // Ignore malformed event payload
      }
    };

    es.addEventListener('worker_status', handleWorkerEvent);
    es.addEventListener('worker_heartbeat', handleWorkerEvent);

    es.onerror = () => {
      handlers.onConnectionChange?.(false);
      if (es) {
        es.close();
        es = null;
      }
      if (!closed) {
        const delay = backoffMs;
        backoffMs = Math.min(30_000, backoffMs * 2);
        retryTimer = window.setTimeout(connect, delay);
      }
    };
  };

  connect();

  return () => {
    closed = true;
    if (retryTimer !== null) {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (es) {
      es.close();
      es = null;
    }
  };
}
