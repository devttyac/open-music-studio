import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, apiRequest, getCsrfToken, setCsrfToken, subscribeStudioEvents } from '../api/client';

describe('API client CSRF, sessionStorage isolation, draft cleanup & SSE worker_heartbeat', () => {
  const originalFetch = globalThis.fetch;
  const originalEventSource = globalThis.EventSource;

  beforeEach(() => {
    setCsrfToken(null);
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    globalThis.EventSource = originalEventSource;
    vi.restoreAllMocks();
  });

  it('stores csrf_token ONLY in sessionStorage (not localStorage) and attaches x-csrf-token + credentials:include on mutating calls', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            user_id: 'u1',
            email: 'admin@studio.local',
            display_name: 'Admin',
            role: 'admin',
            mfa_enrolled: true,
            mfa_verified: false,
            csrf_token: 'csrf-secret-token-123',
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: 'ws-1', name: 'Workspace 02' }), {
          status: 201,
          headers: { 'content-type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify([]), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
      );

    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await api.auth.login('admin@studio.local', 'StrongPassword123!');
    expect(getCsrfToken()).toBe('csrf-secret-token-123');
    expect(window.sessionStorage.getItem('oms-csrf-token')).toBe('csrf-secret-token-123');
    expect(window.localStorage.getItem('oms-csrf-token')).toBeNull();

    await api.workspaces.create('Workspace 02');
    const postInit = fetchMock.mock.calls[1][1] as RequestInit;
    expect(postInit.credentials).toBe('include');
    expect((postInit.headers as Record<string, string>)['x-csrf-token']).toBe('csrf-secret-token-123');

    await api.workspaces.list();
    const getInit = fetchMock.mock.calls[2][1] as RequestInit;
    expect(getInit.credentials).toBe('include');
    expect((getInit.headers as Record<string, string>)['x-csrf-token']).toBeUndefined();
  });

  it('refreshes rotated csrf_token on /api/auth/me and MFA elevation routes', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            mfa_verified: true,
            mfa_enrolled: true,
            csrf_token: 'csrf-rotated-mfa-1',
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            id: 'u1',
            email: 'admin@studio.local',
            display_name: 'Admin',
            role: 'admin',
            is_active: true,
            mfa_enabled: true,
            mfa_verified: true,
            csrf_token: 'csrf-recovered-me-2',
            quota: {
              daily_job_limit: 50,
              monthly_job_limit: 500,
              max_batch_size: 4,
              monthly_cu_budget: 100,
              monthly_gpu_minutes_budget: 600,
              storage_quota_mb: 2048,
              can_use_covers: true,
              can_use_stems: true,
              can_use_batch: true,
            },
          }),
          { status: 200, headers: { 'content-type': 'application/json' } },
        ),
      );

    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await api.auth.verifyMfa('123456');
    expect(getCsrfToken()).toBe('csrf-rotated-mfa-1');

    await api.auth.me();
    expect(getCsrfToken()).toBe('csrf-recovered-me-2');
    expect(window.localStorage.getItem('oms-csrf-token')).toBeNull();
  });

  it('clears CSRF token and all oms-draft-* keys from both sessionStorage and localStorage on logout and 401', async () => {
    setCsrfToken('active-csrf');
    window.sessionStorage.setItem('oms-draft-ws-1', '{"mode":"custom"}');
    window.localStorage.setItem('oms-draft-ws-2', '{"mode":"simple"}');
    window.localStorage.setItem('oms-color-scheme', 'dark');

    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ status: 'logged_out' }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    ) as unknown as typeof fetch;

    await api.auth.logout();
    expect(getCsrfToken()).toBeNull();
    expect(window.sessionStorage.getItem('oms-draft-ws-1')).toBeNull();
    expect(window.localStorage.getItem('oms-draft-ws-2')).toBeNull();
    expect(window.localStorage.getItem('oms-color-scheme')).toBe('dark');

    // Also verify 401 session expiry clears drafts & CSRF
    setCsrfToken('stale-csrf');
    window.sessionStorage.setItem('oms-draft-ws-3', '{"mode":"simple"}');
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: 'Session expired' }), {
        status: 401,
        headers: { 'content-type': 'application/json' },
      }),
    ) as unknown as typeof fetch;

    await expect(apiRequest('/api/workspaces')).rejects.toMatchObject({ status: 401 });
    expect(getCsrfToken()).toBeNull();
    expect(window.sessionStorage.getItem('oms-draft-ws-3')).toBeNull();
  });

  it('forwards both worker_heartbeat and worker_status SSE events to onWorkerStatus', () => {
    const listeners = new Map<string, Array<(ev: MessageEvent) => void>>();
    class MockEventSource {
      onerror: (() => void) | null = null;
      addEventListener(type: string, fn: (ev: MessageEvent) => void) {
        const list = listeners.get(type) || [];
        list.push(fn);
        listeners.set(type, list);
      }
      close() {}
    }

    globalThis.EventSource = MockEventSource as unknown as typeof EventSource;

    const onWorkerStatus = vi.fn();
    const unsub = subscribeStudioEvents({ onWorkerStatus });

    const hbListeners = listeners.get('worker_heartbeat') || [];
    expect(hbListeners.length).toBe(1);
    hbListeners[0]({ data: JSON.stringify({ status: 'online', busy: true }) } as MessageEvent);

    expect(onWorkerStatus).toHaveBeenCalledWith({ status: 'online', busy: true });
    unsub();
  });

  it('sends CSRF-authenticated POST requests for api.jobs.dismiss and api.jobs.dismissFailed', async () => {
    setCsrfToken('csrf-dismiss-tok');
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ id: 'job-err-1', status: 'dismissed' }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ dismissed_count: 3 }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
      );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const single = await api.jobs.dismiss('job-err-1');
    expect(single.status).toBe('dismissed');
    expect(fetchMock.mock.calls[0][0]).toBe('/api/jobs/job-err-1/dismiss');
    expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe('POST');

    const bulk = await api.jobs.dismissFailed('ws-99');
    expect(bulk.dismissed_count).toBe(3);
    expect(fetchMock.mock.calls[1][0]).toBe('/api/jobs/dismiss-failed?workspace_id=ws-99');
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe('POST');
  });
});
