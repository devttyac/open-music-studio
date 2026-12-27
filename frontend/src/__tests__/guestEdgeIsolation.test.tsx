/** Tests verifying guest-edge (:8081) 404 resilience and non-admin batch auto-shutdown isolation. */

import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { UserProfileOut, WorkerTelemetry, WorkspaceOut } from '../types/api';
import { ApiError } from '../api/client';

const guestUser: UserProfileOut = {
  id: 'user-guest-1',
  email: 'guest@example.com',
  display_name: 'Guest Creator',
  role: 'user',
  is_active: true,
  mfa_enabled: true,
  mfa_verified: true,
  quota: {
    daily_job_limit: 25,
    monthly_job_limit: 300,
    max_batch_size: 4,
    monthly_cu_budget: 20,
    monthly_gpu_minutes_budget: 240,
    storage_quota_mb: 2048,
    can_use_covers: true,
    can_use_stems: true,
    can_use_batch: true,
  },
  csrf_token: 'csrf-guest',
};

const adminUser: UserProfileOut = {
  ...guestUser,
  id: 'admin-1',
  email: 'admin@example.com',
  display_name: 'Studio Admin',
  role: 'admin',
  csrf_token: 'csrf-admin',
};

const baseWorkspace: WorkspaceOut = {
  id: 'ws-1',
  owner_user_id: 'admin-1',
  name: 'Default Workspace',
  description: '',
  is_default: true,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

const onlineWorker: WorkerTelemetry = {
  worker_id: 'colab-auto-1',
  gpu_model: 'L4',
  status: 'online',
  busy: false,
  vram_used_mb: 1024,
  vram_total_mb: 24576,
  uptime_sec: 120,
  idle_sec: 5,
  idle_shutdown_minutes: 15,
  auto_shutdown_remaining_sec: 895,
  estimated_cu_session: 0.25,
  shutdown_requested: false,
  last_seen_at: '2026-01-01T00:02:00Z',
};

const mockBatchesList = vi.fn();
const mockBatchesCreate = vi.fn();
const mockStatsMe = vi.fn();
const mockStatsGlobal = vi.fn();
const mockWorkerWake = vi.fn();
const mockAdminShutdown = vi.fn();
const mockAdminListUsers = vi.fn();
const mockAdminCreateUser = vi.fn();
const mockAdminDisableUser = vi.fn();
const mockAdminResetMfa = vi.fn();
const mockAdminListAudit = vi.fn();
const mockAuthMe = vi.fn();

const sampleMyStats = {
  jobs_total: 4,
  completed_jobs: 4,
  failed_jobs: 0,
  success_rate_pct: 100,
  tracks_created: 4,
  estimated_cu_today: 0.25,
  estimated_cu_month: 1.5,
  estimated_cu_total: 3.0,
  monthly_cu_budget: 20,
  disk_used_bytes: 10 * 1024 * 1024,
  disk_used_mb: 10,
  disk_quota_mb: 2048,
  api_http_latency: { p50_ms: 12, p95_ms: 42 },
  latencies: {
    queue_wait_ms: { p50: 10, p95: 20 },
    gpu_infer_ms: { p50: 1200, p95: 2400 },
    upload_ms: { p50: 150, p95: 300 },
    total_ms: { p50: 1400, p95: 2700 },
  },
  workers: [],
};

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client');
  return {
    ...actual,
    subscribeStudioEvents: (handlers: { onConnectionChange?: (c: boolean) => void }) => {
      handlers.onConnectionChange?.(true);
      return () => undefined;
    },
    api: {
      ...actual.api,
      auth: { ...actual.api.auth, me: () => mockAuthMe() },
      workspaces: { ...actual.api.workspaces, list: vi.fn(async () => [baseWorkspace]) },
      tracks: { ...actual.api.tracks, list: vi.fn(async () => []) },
      jobs: { ...actual.api.jobs, list: vi.fn(async () => []) },
      seeds: { ...actual.api.seeds, list: vi.fn(async () => []) },
      batches: {
        ...actual.api.batches,
        list: (...args: unknown[]) => mockBatchesList(...args),
        create: (...args: unknown[]) => mockBatchesCreate(...args),
      },
      stats: {
        ...actual.api.stats,
        me: () => mockStatsMe(),
        global: () => mockStatsGlobal(),
      },
      workerControl: { ...actual.api.workerControl, wake: () => mockWorkerWake() },
      admin: {
        ...actual.api.admin,
        shutdownWorker: (...args: unknown[]) => mockAdminShutdown(...args),
        listUsers: () => mockAdminListUsers(),
        createUser: (...args: unknown[]) => mockAdminCreateUser(...args),
        disableUser: (...args: unknown[]) => mockAdminDisableUser(...args),
        resetMfa: (...args: unknown[]) => mockAdminResetMfa(...args),
        listAudit: (...args: unknown[]) => mockAdminListAudit(...args),
      },
    },
  };
});

describe('Guest-edge (:8081) isolation & graceful error handling', () => {
  beforeEach(() => {
    mockAuthMe.mockReset();
    mockAuthMe.mockResolvedValue(adminUser);
    mockStatsMe.mockReset();
    mockStatsMe.mockResolvedValue({ ...sampleMyStats, workers: [] });
    mockStatsGlobal.mockReset();
    mockWorkerWake.mockReset();
    mockAdminShutdown.mockReset();
    mockAdminListUsers.mockReset();
    mockAdminListUsers.mockResolvedValue([]);
    mockAdminCreateUser.mockReset();
    mockAdminDisableUser.mockReset();
    mockAdminResetMfa.mockReset();
    mockAdminListAudit.mockReset();
    mockAdminListAudit.mockResolvedValue([]);
    mockBatchesList.mockReset();
    mockBatchesList.mockResolvedValue([]);
    mockBatchesCreate.mockReset();
    mockBatchesCreate.mockResolvedValue({
      id: 'batch-1',
      workspace_id: 'ws-1',
      name: 'Studio Batch Run',
      status: 'queued',
      total_items: 2,
      completed_items: 0,
      failed_items: 0,
      auto_shutdown_gpu: false,
      created_at: '2026-01-01T00:00:00Z',
    });
  });

  it('hides GPU auto-shutdown toggle for non-admin users and submits auto_shutdown_gpu: false', async () => {
    const { BatchQueueView } = await import('../views/BatchQueueView');
    render(<BatchQueueView user={guestUser} workspaceId="ws-1" refreshSignal={0} />);

    expect(screen.queryByText(/auto-drain & shut down gpu worker/i)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /submit batch queue/i }));
    await waitFor(() => expect(mockBatchesCreate).toHaveBeenCalledTimes(1));
    expect(mockBatchesCreate.mock.calls[0][0]).toMatchObject({
      workspace_id: 'ws-1',
      auto_shutdown_gpu: false,
    });
  });

  it('shows GPU auto-shutdown toggle for admin users', async () => {
    const { BatchQueueView } = await import('../views/BatchQueueView');
    render(<BatchQueueView user={adminUser} workspaceId="ws-1" refreshSignal={0} />);

    await waitFor(() => expect(mockBatchesList).toHaveBeenCalledTimes(1));
    const checkbox = screen.getByRole('checkbox') as HTMLInputElement;
    expect(checkbox.checked).toBe(true);
  });

  it('handles 404 on /api/worker-control/wake gracefully on the external guest listener without false wake_failed', async () => {
    mockWorkerWake.mockRejectedValueOnce(new ApiError(404, 'Not Found'));
    const { App } = await import('../App');
    render(<App />);

    const wakeBtn = await screen.findByTestId('wake-gpu-btn');
    fireEvent.click(wakeBtn);

    await waitFor(() =>
      expect(screen.getByText(/gpu control is disabled on the external guest listener/i)).toBeTruthy(),
    );
    expect(screen.queryByTestId('gpu-wake-failed-banner')).toBeNull();
  });

  it('handles 404 on /api/admin/worker/shutdown gracefully on the external guest listener', async () => {
    mockStatsMe.mockResolvedValue({ workers: [onlineWorker] });
    mockAdminShutdown.mockRejectedValueOnce(new ApiError(404, 'Not Found'));

    // HTMLDialogElement.showModal stub for jsdom
    if (typeof HTMLDialogElement !== 'undefined' && !HTMLDialogElement.prototype.showModal) {
      HTMLDialogElement.prototype.showModal = function showModal() {
        this.setAttribute('open', '');
      };
      HTMLDialogElement.prototype.close = function close() {
        this.removeAttribute('open');
      };
    }

    const { App } = await import('../App');
    render(<App />);

    const shutdownBtn = await screen.findByRole('button', { name: /drain & shut down gpu/i });
    await waitFor(() => expect((shutdownBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(shutdownBtn);

    const confirmBtn = await screen.findByRole('button', { name: /^drain & shut down$/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(mockAdminShutdown).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByText(/gpu control is disabled on the external guest listener/i)).toBeTruthy(),
    );
  });

  it('keeps personal stats rendered in StatsView when /api/stats/global returns 404, and does not misattribute /api/stats/me 404', async () => {
    const { StatsView } = await import('../views/StatsView');
    mockStatsGlobal.mockRejectedValueOnce(new ApiError(404, 'Not Found'));

    const { unmount } = render(<StatsView user={adminUser} />);
    await waitFor(() =>
      expect(screen.getByText(/global admin stats are disabled on the external guest listener/i)).toBeTruthy(),
    );
    expect(screen.getByText('4 / 4')).toBeTruthy();
    unmount();

    // Non-admin /api/stats/me 404 must NOT falsely blame global admin stats
    mockStatsMe.mockRejectedValueOnce(new ApiError(404, 'Personal endpoint missing'));
    render(<StatsView user={guestUser} />);
    await waitFor(() => expect(screen.getByText(/personal endpoint missing/i)).toBeTruthy());
    expect(screen.queryByText(/global admin stats are disabled/i)).toBeNull();
  });

  it('handles 404 gracefully across AdminView tab load, user creation mutation, and audit filter submit', async () => {
    const { AdminView } = await import('../views/AdminView');
    mockAdminListUsers.mockRejectedValueOnce(new ApiError(404, 'Not Found'));
    mockAdminCreateUser.mockRejectedValueOnce(new ApiError(404, 'Not Found'));
    mockAdminListAudit.mockRejectedValue(new ApiError(404, 'Not Found'));

    render(<AdminView />);
    await waitFor(() =>
      expect(screen.getByText(/admin endpoints are disabled on the external guest listener/i)).toBeTruthy(),
    );

    // Trigger createUser mutation 404
    fireEvent.change(screen.getByPlaceholderText('creator@studio.local'), {
      target: { value: 'newguest@example.com' },
    });
    fireEvent.change(screen.getByPlaceholderText('Studio Creator'), {
      target: { value: 'New Guest' },
    });
    fireEvent.change(screen.getByLabelText(/temp password/i), {
      target: { value: 'VeryStrongPass123!' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create user/i }));
    await waitFor(() => expect(mockAdminCreateUser).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByText(/admin endpoints are disabled on the external guest listener/i)).toBeTruthy(),
    );

    // Switch to Audit Log tab and submit filter form (must catch cleanly with no unhandled rejection)
    fireEvent.click(screen.getByRole('tab', { name: /audit log/i }));
    await waitFor(() => expect(mockAdminListAudit).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: /^filter$/i }));
    await waitFor(() => expect(mockAdminListAudit).toHaveBeenCalledTimes(2));
    expect(screen.getByText(/admin endpoints are disabled on the external guest listener/i)).toBeTruthy();
  });

  it('preserves backend JSON 404 messages (string, structured object, empty detail) in AdminView while mapping Nginx 404 to guest-edge notice', async () => {
    const { AdminView } = await import('../views/AdminView');
    mockAdminListUsers.mockResolvedValue([
      {
        id: 'u-deleted',
        email: 'gone@example.com',
        display_name: 'Deleted User',
        role: 'user',
        is_active: true,
        mfa_enabled: true,
        created_at: '2026-01-01T00:00:00Z',
        quota: guestUser.quota,
      },
    ]);
    mockAdminDisableUser
      .mockRejectedValueOnce(new ApiError(404, 'User not found', null, 'User not found'))
      .mockRejectedValueOnce(new ApiError(404, 'Not found', null, 'Not found'))
      .mockRejectedValueOnce(
        new ApiError(404, 'Not found', 'NOT_FOUND', { message: 'Not found', code: 'NOT_FOUND' }),
      )
      .mockRejectedValueOnce(new ApiError(404, 'Request failed (404)', 'MISSING_RECORD', { code: 'MISSING_RECORD' }))
      .mockRejectedValueOnce(new ApiError(404, '', null, ''));
    mockAdminResetMfa
      .mockRejectedValueOnce(new ApiError(404, 'User not found'))
      .mockRejectedValueOnce(
        new ApiError(
          404,
          'Request failed with status 404',
          null,
          '<html><head><title>404 Not Found</title></head><body><h1>404 Not Found</h1></body></html>',
        ),
      );

    render(<AdminView />);
    await screen.findByText('Deleted User');

    // Backend JSON 404 with detail === message preserves "User not found"
    fireEvent.click(screen.getByRole('button', { name: /^disable$/i }));
    await waitFor(() => expect(mockAdminDisableUser).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('User not found'));
    expect(screen.queryByText(/external guest listener/i)).toBeNull();

    // Backend JSON 404 with {"detail": "Not found"} on private :8080 preserves "Not found"
    fireEvent.click(screen.getByRole('button', { name: /^disable$/i }));
    await waitFor(() => expect(mockAdminDisableUser).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Not found'));

    // Structured JSON object 404 with {"detail": {"message": "Not found", "code": "NOT_FOUND"}} is preserved
    fireEvent.click(screen.getByRole('button', { name: /^disable$/i }));
    await waitFor(() => expect(mockAdminDisableUser).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Not found'));

    // Structured JSON object 404 without message (fallback "Request failed (404)") is not misclassified as guest-edge
    fireEvent.click(screen.getByRole('button', { name: /^disable$/i }));
    await waitFor(() => expect(mockAdminDisableUser).toHaveBeenCalledTimes(4));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Request failed (404)'));

    // Backend JSON 404 with empty string {"detail": ""} falls back cleanly instead of blaming guest-edge
    fireEvent.click(screen.getByRole('button', { name: /^disable$/i }));
    await waitFor(() => expect(mockAdminDisableUser).toHaveBeenCalledTimes(5));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Request failed'));

    // Backend 404 without detail also preserves specific message "User not found"
    fireEvent.click(screen.getByRole('button', { name: /reset mfa/i }));
    await waitFor(() => expect(mockAdminResetMfa).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('User not found'));

    // Nginx HTML 404 parsed as "Request failed with status 404" maps to the guest-edge notice
    fireEvent.click(screen.getByRole('button', { name: /reset mfa/i }));
    await waitFor(() => expect(mockAdminResetMfa).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toMatch(
        /admin endpoints are disabled on the external guest listener/i,
      ),
    );
  });
});
