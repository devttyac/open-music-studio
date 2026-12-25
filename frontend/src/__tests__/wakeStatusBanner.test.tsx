import { render, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { AppShell } from '../components/AppShell';
import type { UserProfileOut, WorkerTelemetry, WorkspaceOut } from '../types/api';

const baseUser: UserProfileOut = {
  id: 'u-1',
  email: 'user@example.com',
  display_name: 'Studio User',
  role: 'user',
  is_active: true,
  mfa_enabled: true,
  mfa_verified: true,
  quota: {
    daily_job_limit: 25,
    monthly_job_limit: 200,
    max_batch_size: 4,
    monthly_cu_budget: 50,
    monthly_gpu_minutes_budget: 600,
    storage_quota_mb: 2048,
    can_use_covers: true,
    can_use_stems: true,
    can_use_batch: true,
  },
};

const adminUser: UserProfileOut = {
  ...baseUser,
  id: 'u-admin',
  email: 'admin@example.com',
  display_name: 'Admin User',
  role: 'admin',
};

const baseWorkspace: WorkspaceOut = {
  id: 'ws-1',
  owner_user_id: 'u-1',
  name: 'Default',
  description: null,
  is_default: true,
  created_at: '2026-12-25T00:00:00Z',
  updated_at: '2026-12-25T00:00:00Z',
};

function makeWorker(status: WorkerTelemetry['status']): WorkerTelemetry {
  return {
    worker_id: 'colab-auto-1',
    gpu_model: 'L4',
    status,
    busy: false,
    active_job_id: null,
    vram_used_mb: 0,
    vram_total_mb: 24576,
    uptime_sec: 0,
    idle_sec: 0,
    idle_shutdown_minutes: 15,
    auto_shutdown_remaining_sec: 0,
    estimated_cu_session: 0,
    shutdown_requested: false,
    last_seen_at: '2026-12-25T00:00:00Z',
  };
}

function renderShell(
  worker: WorkerTelemetry | null,
  user: UserProfileOut = baseUser,
  onDismiss?: () => void,
  onWakeGpu?: () => Promise<void>,
) {
  return render(
    <AppShell
      user={user}
      activeView="create"
      onSelectView={vi.fn()}
      workspaces={[baseWorkspace]}
      activeWorkspaceId="ws-1"
      onSelectWorkspace={vi.fn()}
      onCreateWorkspace={vi.fn(async () => undefined)}
      worker={worker}
      onDismissWakeError={onDismiss}
      sseConnected={true}
      onWakeGpu={onWakeGpu}
      onShutdownGpu={vi.fn(async () => undefined)}
      themePref="dark"
      resolvedTheme="dark"
      onChangeTheme={vi.fn()}
      onLogout={vi.fn(async () => undefined)}
      onRegenerateRecoveryCodes={vi.fn(async () => [])}
      currentTrack={null}
      isPlaying={false}
      currentTimeSec={0}
      durationSec={0}
      volume={0.9}
      selectedOutputId=""
      onTogglePlay={vi.fn()}
      onPrevTrack={vi.fn()}
      onNextTrack={vi.fn()}
      onSeek={vi.fn()}
      onVolumeChange={vi.fn()}
      onSelectOutputDevice={vi.fn()}
      onToggleStarCurrent={vi.fn()}
      onOpenCurrentInStudio={vi.fn()}
    >
      <div>Studio content</div>
    </AppShell>,
  );
}

describe('AppShell GPU wake status banners', () => {
  it('shows cold-start guidance banner while GPU runtime is waking', () => {
    renderShell(makeWorker('waking'));
    expect(screen.getByTestId('gpu-status-pill').textContent).toContain('Starting GPU…');
    const banner = screen.getByTestId('gpu-waking-banner');
    expect(banner.textContent).toContain('Starting cloud GPU runtime');
    expect(banner.textContent).toContain('2–4 minutes');
  });

  it('shows generic non-operator message to standard users when wake fails', () => {
    const onDismiss = vi.fn();
    renderShell(makeWorker('wake_failed'), baseUser, onDismiss);
    expect(screen.getByTestId('gpu-status-pill').textContent).toContain('GPU Wake Failed');
    const alert = screen.getByTestId('gpu-wake-failed-banner');
    expect(alert.textContent).toContain('temporarily unavailable');
    expect(alert.textContent).not.toContain('oauth_refresh_http_401');
    expect(alert.textContent).not.toContain('Colab OAuth');
    fireEvent.click(screen.getByRole('button', { name: /dismiss gpu wake error/i }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('shows operator log hint only to admins when wake fails', () => {
    renderShell(makeWorker('wake_failed'), adminUser, vi.fn());
    expect(screen.getByTestId('gpu-wake-failed-banner').textContent).toContain(
      'Check open-music-studio-app server logs',
    );
  });

  it('shows Retry Wake GPU inside failure banner for admins only and respects wakeBusy', async () => {
    let resolveWake: (() => void) | null = null;
    const onWake = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveWake = resolve;
        }),
    );

    // Non-admin: hidden
    const { unmount: uUser } = renderShell(makeWorker('wake_failed'), baseUser, vi.fn(), onWake);
    expect(screen.queryByTestId('retry-wake-gpu-btn')).toBeNull();
    uUser();

    // Admin: rendered inside failure banner, invokes onWakeGpu once while busy
    renderShell(makeWorker('wake_failed'), adminUser, vi.fn(), onWake);
    const retryBtn = screen.getByTestId('retry-wake-gpu-btn') as HTMLButtonElement;
    expect(screen.getByTestId('gpu-wake-failed-banner').contains(retryBtn)).toBe(true);
    fireEvent.click(retryBtn);
    fireEvent.click(retryBtn);
    expect(onWake).toHaveBeenCalledTimes(1);
    expect(retryBtn.disabled).toBe(true);
    expect(retryBtn.textContent).toContain('Waking…');
    act(() => {
      resolveWake?.();
    });
    await waitFor(() => expect(retryBtn.disabled).toBe(false));
  });

  it('shows Wake GPU button only to admins when GPU is offline or wake_failed', async () => {
    const onWake = vi.fn(async () => undefined);

    // Non-admin offline: hidden
    const { unmount: u1 } = renderShell(makeWorker('offline'), baseUser, undefined, onWake);
    expect(screen.queryByTestId('wake-gpu-btn')).toBeNull();
    u1();

    // Admin online / busy / waking: hidden
    for (const status of ['online', 'busy', 'waking'] as const) {
      const { unmount } = renderShell(makeWorker(status), adminUser, undefined, onWake);
      expect(screen.queryByTestId('wake-gpu-btn')).toBeNull();
      unmount();
    }

    // Admin offline: visible and invokes onWakeGpu
    const { unmount: u2 } = renderShell(makeWorker('offline'), adminUser, undefined, onWake);
    const btn = screen.getByTestId('wake-gpu-btn');
    fireEvent.click(btn);
    await waitFor(() => expect(onWake).toHaveBeenCalledTimes(1));
    u2();

    // Admin wake_failed: visible for retry
    renderShell(makeWorker('wake_failed'), adminUser, undefined, onWake);
    expect(screen.getByTestId('wake-gpu-btn')).toBeTruthy();
  });
});

let capturedWorkerStatusHandler: ((payload: unknown) => void) | null = null;
const mockStatsMe = vi.fn();
const mockWorkerWake = vi.fn();

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client');
  return {
    ...actual,
    subscribeStudioEvents: (handlers: { onWorkerStatus?: (p: unknown) => void; onConnectionChange?: (c: boolean) => void }) => {
      capturedWorkerStatusHandler = handlers.onWorkerStatus || null;
      handlers.onConnectionChange?.(true);
      return () => {
        capturedWorkerStatusHandler = null;
      };
    },
    api: {
      ...actual.api,
      auth: { ...actual.api.auth, me: vi.fn(async () => adminUser) },
      workspaces: { ...actual.api.workspaces, list: vi.fn(async () => [baseWorkspace]) },
      tracks: { ...actual.api.tracks, list: vi.fn(async () => []) },
      jobs: { ...actual.api.jobs, list: vi.fn(async () => []) },
      seeds: { ...actual.api.seeds, list: vi.fn(async () => []) },
      stats: { ...actual.api.stats, me: () => mockStatsMe() },
      workerControl: { ...actual.api.workerControl, wake: () => mockWorkerWake() },
    },
  };
});

describe('App stateful GPU wake lifecycle', () => {
  beforeEach(() => {
    capturedWorkerStatusHandler = null;
    mockStatsMe.mockReset();
    mockStatsMe.mockResolvedValue({ workers: [] });
    mockWorkerWake.mockReset();
    mockWorkerWake.mockResolvedValue({
      triggered: true,
      status: 'dispatched',
      provider: 'colab',
      detail: '',
    });
  });

  it('triggers POST /api/worker-control/wake when admin clicks Wake GPU', async () => {
    const { App } = await import('../App');
    render(<App />);
    await waitFor(() => expect(screen.getByTestId('wake-gpu-btn')).toBeTruthy());
    fireEvent.click(screen.getByTestId('wake-gpu-btn'));
    await waitFor(() => expect(mockWorkerWake).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId('gpu-waking-banner')).toBeTruthy());
    expect(screen.queryByTestId('wake-gpu-btn')).toBeNull();
  });

  it('guards Wake GPU against double clicks while request is pending', async () => {
    let resolveWake: (() => void) | null = null;
    const onWake = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveWake = resolve;
        }),
    );
    renderShell(makeWorker('offline'), adminUser, undefined, onWake);
    const btn = screen.getByTestId('wake-gpu-btn') as HTMLButtonElement;
    fireEvent.click(btn);
    fireEvent.click(btn);
    expect(onWake).toHaveBeenCalledTimes(1);
    expect(btn.disabled).toBe(true);
    expect(btn.textContent).toContain('Waking…');
    act(() => {
      resolveWake?.();
    });
    await waitFor(() => expect(btn.disabled).toBe(false));
  });

  it('handles already_online, coalesced, disabled, failed, and rejected wake responses', async () => {
    const { App } = await import('../App');

    // coalesced -> waking banner
    mockWorkerWake.mockResolvedValueOnce({
      triggered: false,
      status: 'coalesced',
      provider: 'colab',
      detail: '',
    });
    const r1 = render(<App />);
    await waitFor(() => expect(screen.getByTestId('wake-gpu-btn')).toBeTruthy());
    fireEvent.click(screen.getByTestId('wake-gpu-btn'));
    await waitFor(() => expect(screen.getByTestId('gpu-waking-banner')).toBeTruthy());
    r1.unmount();

    // already_online -> refreshes telemetry to Online
    mockStatsMe.mockResolvedValue({ workers: [] });
    mockWorkerWake.mockResolvedValueOnce({
      triggered: false,
      status: 'already_online',
      provider: 'colab',
      detail: '',
    });
    const r2 = render(<App />);
    const wakeBtn2 = await screen.findByTestId('wake-gpu-btn');
    mockStatsMe.mockResolvedValueOnce({ workers: [makeWorker('online')] });
    fireEvent.click(wakeBtn2);
    await waitFor(() => expect(screen.getByTestId('gpu-status-pill').textContent).toContain('Online'));
    r2.unmount();

    // disabled -> stays offline with toast, never stuck in waking
    mockStatsMe.mockResolvedValue({ workers: [] });
    mockWorkerWake.mockResolvedValueOnce({
      triggered: false,
      status: 'disabled',
      provider: 'none',
      detail: '',
    });
    const r3 = render(<App />);
    await waitFor(() => expect(screen.getByTestId('wake-gpu-btn')).toBeTruthy());
    fireEvent.click(screen.getByTestId('wake-gpu-btn'));
    await waitFor(() => expect(screen.getByText(/auto-wake is disabled/i)).toBeTruthy());
    expect(screen.queryByTestId('gpu-waking-banner')).toBeNull();
    r3.unmount();

    // failed -> wake_failed banner
    mockWorkerWake.mockResolvedValueOnce({
      triggered: false,
      status: 'failed',
      provider: 'colab',
      detail: 'colab_operation_error_9',
    });
    const r4 = render(<App />);
    await waitFor(() => expect(screen.getByTestId('wake-gpu-btn')).toBeTruthy());
    fireEvent.click(screen.getByTestId('wake-gpu-btn'));
    await waitFor(() => expect(screen.getByTestId('gpu-wake-failed-banner')).toBeTruthy());
    expect(screen.getByTestId('gpu-wake-failed-banner').textContent).not.toContain('colab_operation_error_9');
    r4.unmount();

    // rejected promise -> wake_failed banner
    mockWorkerWake.mockRejectedValueOnce(new Error('network_down'));
    const r5 = render(<App />);
    await waitFor(() => expect(screen.getByTestId('wake-gpu-btn')).toBeTruthy());
    fireEvent.click(screen.getByTestId('wake-gpu-btn'));
    await waitFor(() => expect(screen.getByTestId('gpu-wake-failed-banner')).toBeTruthy());
    r5.unmount();
  });

  it('transitions waking -> wake_failed -> preserved across offline poll -> dismiss -> online', async () => {
    const { App } = await import('../App');
    render(<App />);
    await waitFor(() => expect(screen.getByTestId('gpu-status-pill')).toBeTruthy());
    expect(capturedWorkerStatusHandler).not.toBeNull();

    // SSE waking shows banner
    act(() => {
      capturedWorkerStatusHandler?.({ status: 'waking', provider: 'colab' });
    });
    expect(screen.getByTestId('gpu-waking-banner')).toBeTruthy();

    // Stale offline stats event does NOT clobber waking
    await act(async () => {
      capturedWorkerStatusHandler?.({ status: 'offline', provider: 'colab' });
    });
    expect(screen.getByTestId('gpu-waking-banner')).toBeTruthy();

    // SSE wake_failed shows alert without leaking internal details
    act(() => {
      capturedWorkerStatusHandler?.({ status: 'wake_failed', provider: 'colab', detail: 'secret_internal_code' });
    });
    const alert = screen.getByTestId('gpu-wake-failed-banner');
    expect(alert.textContent).not.toContain('secret_internal_code');

    // Dismiss clears alert back to offline
    fireEvent.click(screen.getByRole('button', { name: /dismiss gpu wake error/i }));
    expect(screen.queryByTestId('gpu-wake-failed-banner')).toBeNull();
    expect(screen.getByTestId('gpu-status-pill').textContent).toContain('GPU Offline');

    // Recovery to online clears any wake banner and displays Online telemetry
    mockStatsMe.mockResolvedValue({ workers: [makeWorker('online')] });
    await act(async () => {
      capturedWorkerStatusHandler?.({ status: 'online', provider: 'colab' });
    });
    await waitFor(() => expect(screen.getByTestId('gpu-status-pill').textContent).toContain('Online'));
    expect(screen.queryByTestId('gpu-waking-banner')).toBeNull();
    expect(screen.queryByTestId('gpu-wake-failed-banner')).toBeNull();
  });
});
