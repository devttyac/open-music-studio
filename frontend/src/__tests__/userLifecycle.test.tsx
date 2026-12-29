/**
 * User lifecycle & admin management tests:
 * - Issue #1: admin -> Admin tab -> logout -> standard user login lands on Create view (not blank)
 * - AuthView forced temporary password change flow
 * - AppShell User Menu items, Change Password modal, and 3-step Change Authenticator (MFA) modal
 * - AdminView auto-generated temp password banner, Edit, Reset Password, Unlock, and Delete flows
 */

import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type {
  AdminUserOut,
  MFASetupResponse,
  UserProfileOut,
  WorkspaceOut,
} from '../types/api';

const baseQuota = {
  daily_job_limit: 25,
  monthly_job_limit: 300,
  max_batch_size: 4,
  monthly_cu_budget: 20,
  monthly_gpu_minutes_budget: 240,
  storage_quota_mb: 2048,
  can_use_covers: true,
  can_use_stems: true,
  can_use_batch: true,
};

const adminProfile: UserProfileOut = {
  id: 'admin-1',
  email: 'admin@studio.local',
  display_name: 'Studio Admin',
  role: 'admin',
  is_active: true,
  mfa_enabled: true,
  mfa_verified: true,
  must_change_password: false,
  csrf_token: 'csrf-admin',
  quota: baseQuota,
};

const userProfile: UserProfileOut = {
  id: 'user-1',
  email: 'creator@studio.local',
  display_name: 'Studio Creator',
  role: 'user',
  is_active: true,
  mfa_enabled: true,
  mfa_verified: true,
  must_change_password: false,
  csrf_token: 'csrf-user',
  quota: baseQuota,
};

const defaultWorkspace: WorkspaceOut = {
  id: 'ws-1',
  owner_user_id: 'admin-1',
  name: 'Main Studio',
  description: null,
  is_default: true,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
};

const mockMfaSetup: MFASetupResponse = {
  otpauth_uri: 'otpauth://totp/OpenMusicStudio:creator%40studio.local?secret=JBSWY3DPEHPK3PXP&issuer=OpenMusicStudio',
  secret_manual: 'JBSWY3DPEHPK3PXP',
  issuer: 'OpenMusicStudio',
  account_name: 'creator@studio.local',
};

const sampleRecoveryCodes = Array.from({ length: 10 }, (_, idx) => `REC${idx + 1}-CODE-TEST`);

const mockAuthMe = vi.fn();
const mockAuthLogin = vi.fn();
const mockAuthLogout = vi.fn();
const mockAuthChangePassword = vi.fn();
const mockAuthStartMfaRotate = vi.fn();
const mockAuthConfirmMfaRotate = vi.fn();
const mockAdminListUsers = vi.fn();
const mockAdminCreateUser = vi.fn();
const mockAdminUpdateUser = vi.fn();
const mockAdminResetPassword = vi.fn();
const mockAdminUnlockUser = vi.fn();
const mockAdminDeleteUser = vi.fn();
const mockAdminListPolicies = vi.fn();
const mockAdminListAudit = vi.fn();
const mockTracksList = vi.fn();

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
      auth: {
        ...actual.api.auth,
        me: () => mockAuthMe(),
        login: (...args: unknown[]) => mockAuthLogin(...args),
        logout: () => mockAuthLogout(),
        changePassword: (...args: unknown[]) => mockAuthChangePassword(...args),
        startMfaRotate: (...args: unknown[]) => mockAuthStartMfaRotate(...args),
        confirmMfaRotate: (...args: unknown[]) => mockAuthConfirmMfaRotate(...args),
      },
      workspaces: {
        ...actual.api.workspaces,
        list: vi.fn(async () => [defaultWorkspace]),
        getDraft: vi.fn(async () => ({ workspace_id: 'ws-1', mode: 'simple', payload: {}, updated_at: null })),
      },
      tracks: { ...actual.api.tracks, list: (...args: unknown[]) => mockTracksList(...args) },
      jobs: { ...actual.api.jobs, list: vi.fn(async () => []) },
      seeds: { ...actual.api.seeds, list: vi.fn(async () => []) },
      stats: {
        ...actual.api.stats,
        me: vi.fn(async () => ({
          user_id: 'admin-1',
          jobs_total: 0,
          jobs_by_type: {},
          completed_jobs: 0,
          failed_jobs: 0,
          success_rate_pct: 100,
          tracks_created: 0,
          disk_used_bytes: 0,
          disk_quota_bytes: 2048 * 1024 * 1024,
          disk_used_mb: 0,
          disk_quota_mb: 2048,
          estimated_cu_today: 0,
          estimated_cu_month: 0,
          estimated_cu_total: 0,
          monthly_cu_budget: 20,
          latencies: {
            queue_wait_ms: { p50: 0, p95: 0 },
            gpu_infer_ms: { p50: 0, p95: 0 },
            upload_ms: { p50: 0, p95: 0 },
            total_ms: { p50: 0, p95: 0 },
          },
          api_http_latency: { p50_ms: 0, p95_ms: 0 },
          workers: [],
        })),
      },
      admin: {
        ...actual.api.admin,
        listUsers: () => mockAdminListUsers(),
        createUser: (...args: unknown[]) => mockAdminCreateUser(...args),
        updateUser: (...args: unknown[]) => mockAdminUpdateUser(...args),
        resetPassword: (...args: unknown[]) => mockAdminResetPassword(...args),
        unlockUser: (...args: unknown[]) => mockAdminUnlockUser(...args),
        deleteUser: (...args: unknown[]) => mockAdminDeleteUser(...args),
        listRetentionPolicies: () => mockAdminListPolicies(),
        listAudit: () => mockAdminListAudit(),
      },
    },
  };
});

beforeEach(() => {
  vi.clearAllMocks();
  mockTracksList.mockResolvedValue([]);
  if (typeof HTMLDialogElement !== 'undefined') {
    if (typeof HTMLDialogElement.prototype.showModal !== 'function') {
      HTMLDialogElement.prototype.showModal = function () {
        this.setAttribute('open', '');
      };
    }
    if (typeof HTMLDialogElement.prototype.close !== 'function') {
      HTMLDialogElement.prototype.close = function () {
        this.removeAttribute('open');
      };
    }
  }
  Object.defineProperty(HTMLMediaElement.prototype, 'pause', {
    value: vi.fn(),
    configurable: true,
  });
  Object.defineProperty(HTMLMediaElement.prototype, 'load', {
    value: vi.fn(),
    configurable: true,
  });
});

describe('App session reset view isolation (Issue #1)', () => {
  it('resets activeView from admin to create on logout so standard user does not hit a blank screen', async () => {
    mockAuthMe.mockResolvedValueOnce(adminProfile);
    mockAdminListUsers.mockResolvedValue([]);
    mockAuthLogout.mockResolvedValueOnce(undefined);
    mockAuthLogin.mockResolvedValueOnce({
      user_id: userProfile.id,
      email: userProfile.email,
      display_name: userProfile.display_name,
      role: 'user',
      mfa_enrolled: true,
      mfa_verified: true,
      must_change_password: false,
      csrf_token: 'csrf-user',
    });

    const { App } = await import('../App');
    render(<App />);

    const adminNavBtn = await screen.findByRole('button', { name: /^admin$/i });
    fireEvent.click(adminNavBtn);
    await screen.findByRole('heading', { name: /admin control center/i });

    // Logout as admin
    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    fireEvent.click(screen.getByRole('button', { name: /log out/i }));
    await screen.findByRole('heading', { name: /sign in to open music studio/i });

    // Log in as standard user
    mockAuthMe.mockResolvedValueOnce(userProfile);
    fireEvent.change(screen.getByLabelText(/email/i), {
      target: { value: userProfile.email },
    });
    fireEvent.change(screen.getByLabelText(/password/i), {
      target: { value: 'StrongPass123!' },
    });
    fireEvent.click(screen.getByRole('button', { name: /^continue$/i }));

    // Must land on Create view, not blank Admin view
    await waitFor(() => {
      const createNav = screen.getByRole('button', { name: /^create$/i });
      expect(createNav.getAttribute('aria-current')).toBe('page');
    });
    expect(screen.queryByRole('heading', { name: /admin control center/i })).toBeNull();
  });
});

describe('AuthView force_password_change step', () => {
  it('renders forced password change form, validates mismatch, submits changePassword, and calls onAuthenticated', async () => {
    const { AuthView } = await import('../views/AuthView');
    const onAuthenticated = vi.fn(async () => undefined);
    mockAuthChangePassword.mockResolvedValueOnce({
      password_changed: true,
      csrf_token: 'csrf-fresh',
    });

    render(
      <AuthView
        initialStep="force_password_change"
        accountEmail="creator@studio.local"
        resolvedTheme="light"
        onChangeTheme={vi.fn()}
        onAuthenticated={onAuthenticated}
      />,
    );

    expect(screen.getByRole('heading', { name: /change temporary password/i })).toBeTruthy();

    fireEvent.change(screen.getByLabelText(/current temporary password/i), {
      target: { value: 'TempPass12345!' },
    });
    fireEvent.change(screen.getByLabelText(/^new password$/i), {
      target: { value: 'NewStrongPass1!' },
    });
    fireEvent.change(screen.getByLabelText(/confirm new password/i), {
      target: { value: 'MismatchPass1!' },
    });

    fireEvent.click(screen.getByRole('button', { name: /update password & continue/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/do not match/i);
    expect(mockAuthChangePassword).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText(/confirm new password/i), {
      target: { value: 'NewStrongPass1!' },
    });
    fireEvent.click(screen.getByRole('button', { name: /update password & continue/i }));

    await waitFor(() => {
      expect(mockAuthChangePassword).toHaveBeenCalledWith('TempPass12345!', 'NewStrongPass1!');
      expect(onAuthenticated).toHaveBeenCalledTimes(1);
    });
  });
});

describe('AppShell User Menu, Change Password, and MFA Rotation', () => {
  async function renderShellWithCallbacks(overrides: Record<string, unknown> = {}) {
    const { AppShell } = await import('../components/AppShell');
    const onChangePassword = vi.fn(async () => undefined);
    const onStartMfaRotate = vi.fn(async () => mockMfaSetup);
    const onConfirmMfaRotate = vi.fn(async () => sampleRecoveryCodes);

    render(
      <AppShell
        user={userProfile}
        activeView="create"
        onSelectView={vi.fn()}
        workspaces={[defaultWorkspace]}
        activeWorkspaceId="ws-1"
        onSelectWorkspace={vi.fn()}
        onCreateWorkspace={vi.fn(async () => undefined)}
        worker={null}
        sseConnected={true}
        onShutdownGpu={vi.fn(async () => undefined)}
        themePref="light"
        resolvedTheme="light"
        onChangeTheme={vi.fn()}
        onLogout={vi.fn(async () => undefined)}
        onChangePassword={onChangePassword}
        onStartMfaRotate={onStartMfaRotate}
        onConfirmMfaRotate={onConfirmMfaRotate}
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
        {...overrides}
      >
        <div>Workspace body</div>
      </AppShell>,
    );

    return { onChangePassword, onStartMfaRotate, onConfirmMfaRotate };
  }

  it('lists all four user menu actions and submits Change Password modal', async () => {
    const { onChangePassword } = await renderShellWithCallbacks();

    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    expect(screen.getByRole('button', { name: /change password/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /change authenticator \(mfa\)/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /regenerate recovery codes/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /log out/i })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /change password/i }));
    const dialog = await screen.findByRole('dialog');

    fireEvent.change(within(dialog).getByLabelText(/current password/i), {
      target: { value: 'OldStrongPass1!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/^new password$/i), {
      target: { value: 'NewStrongPass1!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/confirm new password/i), {
      target: { value: 'DifferentPass1!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/6-digit authenticator code/i), {
      target: { value: '123456' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /update password/i }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(/do not match/i);
    expect(onChangePassword).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText(/confirm new password/i), {
      target: { value: 'NewStrongPass1!' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /update password/i }));

    await waitFor(() => {
      expect(onChangePassword).toHaveBeenCalledWith('OldStrongPass1!', 'NewStrongPass1!', '123456');
    });
    expect(await within(dialog).findByRole('status')).toHaveTextContent(/password updated/i);
  });

  it('completes 3-step Change Authenticator (MFA) flow and leaves MFA intact on Step 2 cancel', async () => {
    const { onStartMfaRotate, onConfirmMfaRotate } = await renderShellWithCallbacks();

    // Open and cancel at Step 2 -> must note existing MFA unchanged
    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    fireEvent.click(screen.getByRole('button', { name: /change authenticator \(mfa\)/i }));
    let dialog = await screen.findByRole('dialog');

    fireEvent.change(within(dialog).getByLabelText(/current password/i), {
      target: { value: 'CurrentPass123!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/current 6-digit authenticator code/i), {
      target: { value: '111222' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /^continue$/i }));

    await waitFor(() => {
      expect(onStartMfaRotate).toHaveBeenCalledWith('CurrentPass123!', '111222');
    });
    expect(await within(dialog).findByTestId('mfa-rotate-manual-secret')).toHaveTextContent('JBSWY3DPEHPK3PXP');

    fireEvent.click(within(dialog).getByRole('button', { name: /^cancel$/i }));
    expect(onConfirmMfaRotate).not.toHaveBeenCalled();
    expect(await screen.findByTestId('mfa-rotate-cancelled-banner')).toHaveTextContent(/unchanged/i);

    // Re-open and complete all 3 steps
    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    fireEvent.click(screen.getByRole('button', { name: /change authenticator \(mfa\)/i }));
    dialog = await screen.findByRole('dialog');

    fireEvent.change(within(dialog).getByLabelText(/current password/i), {
      target: { value: 'CurrentPass123!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/current 6-digit authenticator code/i), {
      target: { value: '111222' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /^continue$/i }));
    await within(dialog).findByTestId('mfa-rotate-manual-secret');

    fireEvent.change(within(dialog).getByLabelText(/new 6-digit verification code/i), {
      target: { value: '654321' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /verify & replace mfa/i }));

    await waitFor(() => {
      expect(onConfirmMfaRotate).toHaveBeenCalledWith('654321');
    });
    const codeGrid = await within(dialog).findByTestId('mfa-rotate-recovery-codes');
    expect(codeGrid.textContent).toContain('REC1-CODE-TEST');

    const doneBtn = within(dialog).getByRole('button', { name: /^done$/i }) as HTMLButtonElement;
    expect(doneBtn.disabled).toBe(true);
    fireEvent.click(within(dialog).getByLabelText(/safely stored these 10 recovery codes/i));
    expect(doneBtn.disabled).toBe(false);
    fireEvent.click(doneBtn);
  });
});

describe('AdminView user lifecycle controls', () => {
  const adminRow: AdminUserOut = {
    id: 'admin-1',
    email: 'admin@studio.local',
    display_name: 'Studio Admin',
    role: 'admin',
    is_active: true,
    mfa_required: true,
    mfa_enabled: true,
    must_change_password: false,
    is_locked: false,
    created_at: '2026-01-01T00:00:00Z',
    quota: baseQuota,
  };

  const targetRow: AdminUserOut = {
    id: 'user-2',
    email: 'user@studio.local',
    display_name: 'Locked Creator',
    role: 'user',
    is_active: true,
    mfa_required: true,
    mfa_enabled: false,
    must_change_password: true,
    is_locked: true,
    created_at: '2026-01-02T00:00:00Z',
    quota: baseQuota,
  };

  it('auto-generates temp password, edits user, resets password, unlocks, and enforces email match on delete', async () => {
    const { AdminView } = await import('../views/AdminView');
    mockAdminListUsers.mockResolvedValue([adminRow, targetRow]);
    mockAdminCreateUser.mockResolvedValueOnce({
      ...targetRow,
      id: 'user-3',
      email: 'new@studio.local',
      display_name: 'New Creator',
      temp_password: 'GenTempPassword99!',
    });
    mockAdminUpdateUser.mockResolvedValueOnce({
      ...targetRow,
      display_name: 'Renamed Creator',
    });
    mockAdminResetPassword.mockResolvedValueOnce({
      user_id: targetRow.id,
      must_change_password: true,
      temp_password: 'ResetTempPassword88!',
    });
    mockAdminUnlockUser.mockResolvedValueOnce({
      user_id: targetRow.id,
      is_locked: false,
    });
    mockAdminDeleteUser.mockResolvedValueOnce({
      user_id: targetRow.id,
      deleted: true,
      reclaimed_bytes: 1024 * 1024,
    });

    render(<AdminView currentUserId="admin-1" />);
    await screen.findByText('Locked Creator');

    // Status badges for locked + pending password reset + MFA states
    expect(screen.getByText('MFA On')).toBeTruthy();
    expect(screen.getByText('MFA Pending')).toBeTruthy();
    expect(screen.getByText('Password Reset Pending')).toBeTruthy();
    expect(screen.getByText('Locked')).toBeTruthy();

    // Self-delete and self-disable disabled for currentUserId
    const selfRow = screen.getByText('Studio Admin').closest('tr')!;
    expect((within(selfRow).getByRole('button', { name: /^delete$/i }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(selfRow).getByRole('button', { name: /^disable$/i }) as HTMLButtonElement).disabled).toBe(true);

    // Self Edit modal disables role select to prevent self-demotion
    fireEvent.click(within(selfRow).getByRole('button', { name: /^edit$/i }));
    let dialog = await screen.findByRole('dialog');
    expect((within(dialog).getByLabelText(/^role$/i) as HTMLSelectElement).disabled).toBe(true);
    fireEvent.click(within(dialog).getByRole('button', { name: /^cancel$/i }));

    // Provision user with default auto-generated temp password checkbox checked
    fireEvent.change(screen.getByPlaceholderText('creator@studio.local'), {
      target: { value: 'new@studio.local' },
    });
    fireEvent.change(screen.getByPlaceholderText('Studio Creator'), {
      target: { value: 'New Creator' },
    });
    fireEvent.click(screen.getByRole('button', { name: /create user/i }));

    await waitFor(() => {
      expect(mockAdminCreateUser).toHaveBeenCalledWith({
        email: 'new@studio.local',
        display_name: 'New Creator',
        role: 'user',
        generate_temp_password: true,
      });
    });
    expect(await screen.findByTestId('temp-password-value')).toHaveTextContent('GenTempPassword99!');
    fireEvent.click(screen.getByRole('button', { name: /^dismiss$/i }));

    // Target user row actions
    const otherRow = screen.getByText('Locked Creator').closest('tr')!;

    // Edit display name
    fireEvent.click(within(otherRow).getByRole('button', { name: /^edit$/i }));
    dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/display name/i), {
      target: { value: 'Renamed Creator' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /save changes/i }));
    await waitFor(() => {
      expect(mockAdminUpdateUser).toHaveBeenCalledWith('user-2', {
        display_name: 'Renamed Creator',
        role: 'user',
      });
    });

    // Reset password (auto-gen)
    fireEvent.click(within(otherRow).getByRole('button', { name: /reset password/i }));
    dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: /^reset password$/i }));
    await waitFor(() => {
      expect(mockAdminResetPassword).toHaveBeenCalledWith('user-2', {
        generate_temp_password: true,
      });
    });
    expect(await screen.findByTestId('temp-password-value')).toHaveTextContent('ResetTempPassword88!');

    // Unlock
    fireEvent.click(within(otherRow).getByRole('button', { name: /^unlock$/i }));
    await waitFor(() => {
      expect(mockAdminUnlockUser).toHaveBeenCalledWith('user-2');
    });

    // Delete requires exact email match
    fireEvent.click(within(otherRow).getByRole('button', { name: /^delete$/i }));
    dialog = await screen.findByRole('dialog');
    const confirmDeleteBtn = within(dialog).getByRole('button', {
      name: /permanently delete user/i,
    }) as HTMLButtonElement;
    expect(confirmDeleteBtn.disabled).toBe(true);

    fireEvent.change(within(dialog).getByPlaceholderText('user@studio.local'), {
      target: { value: 'wrong@studio.local' },
    });
    expect(confirmDeleteBtn.disabled).toBe(true);

    fireEvent.change(within(dialog).getByPlaceholderText('user@studio.local'), {
      target: { value: 'user@studio.local' },
    });
    expect(confirmDeleteBtn.disabled).toBe(false);
    fireEvent.click(confirmDeleteBtn);

    await waitFor(() => {
      expect(mockAdminDeleteUser).toHaveBeenCalledWith('user-2');
    });
  });

  it('shows modal-local errors inside Edit and Delete dialogs on 400/409, clipboard fallback, and clears oneTimeTempPw on tab switch', async () => {
    const { ApiError } = await import('../api/client');
    const { AdminView } = await import('../views/AdminView');
    mockAdminListUsers.mockResolvedValue([adminRow, targetRow]);
    mockAdminListPolicies.mockResolvedValue([]);
    mockAdminUpdateUser.mockRejectedValueOnce(new ApiError(400, 'Display name rejected', null, 'Display name rejected'));
    mockAdminDeleteUser.mockRejectedValueOnce(new ApiError(409, 'User has active running job', null, 'User has active running job'));
    mockAdminCreateUser.mockResolvedValueOnce({
      ...targetRow,
      id: 'user-9',
      email: 'temp@studio.local',
      display_name: 'Temp Creator',
      temp_password: 'OneTimeTempPass77!',
    });

    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: vi.fn().mockRejectedValue(new Error('NotAllowedError')) },
      configurable: true,
    });

    try {
      render(<AdminView currentUserId="admin-1" />);
      await screen.findByText('Locked Creator');

      // Edit dialog shows 400 error inside modal
      const otherRow = screen.getByText('Locked Creator').closest('tr')!;
      fireEvent.click(within(otherRow).getByRole('button', { name: /^edit$/i }));
      let dialog = await screen.findByRole('dialog');
      fireEvent.click(within(dialog).getByRole('button', { name: /save changes/i }));
      expect(await within(dialog).findByRole('alert')).toHaveTextContent('Display name rejected');
      fireEvent.click(within(dialog).getByRole('button', { name: /^cancel$/i }));

      // Delete dialog shows 409 error inside modal
      fireEvent.click(within(otherRow).getByRole('button', { name: /^delete$/i }));
      dialog = await screen.findByRole('dialog');
      fireEvent.change(within(dialog).getByPlaceholderText('user@studio.local'), {
        target: { value: 'user@studio.local' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: /permanently delete user/i }));
      expect(await within(dialog).findByRole('alert')).toHaveTextContent('User has active running job');
      fireEvent.click(within(dialog).getByRole('button', { name: /^cancel$/i }));

      // Create user -> clipboard failure shows manual-copy fallback notice
      fireEvent.change(screen.getByPlaceholderText('creator@studio.local'), {
        target: { value: 'temp@studio.local' },
      });
      fireEvent.change(screen.getByPlaceholderText('Studio Creator'), {
        target: { value: 'Temp Creator' },
      });
      fireEvent.click(screen.getByRole('button', { name: /create user/i }));
      const tempBanner = await screen.findByTestId('one-time-temp-password-banner');
      fireEvent.click(within(tempBanner).getByRole('button', { name: /^copy$/i }));
      expect(await within(tempBanner).findByRole('alert')).toHaveTextContent(/select and copy.*manually/i);

      // Switching away from Users tab clears oneTimeTempPw
      fireEvent.click(screen.getByRole('tab', { name: /housekeeping & retention/i }));
      await waitFor(() => expect(mockAdminListPolicies).toHaveBeenCalledTimes(1));
      expect(screen.queryByTestId('one-time-temp-password-banner')).toBeNull();

      // Returning to Users tab keeps it cleared
      fireEvent.click(screen.getByRole('tab', { name: /users & quotas/i }));
      await screen.findByText('Locked Creator');
      expect(screen.queryByTestId('one-time-temp-password-banner')).toBeNull();
    } finally {
      Object.defineProperty(navigator, 'clipboard', {
        value: originalClipboard,
        configurable: true,
      });
    }
  });
});

describe('r2 remediation regressions (AuthView sign-out, AppShell regen reset, App refresh error toast)', () => {
  it('allows signing out from force_password_change back to login view', async () => {
    const { AuthView } = await import('../views/AuthView');
    mockAuthLogout.mockResolvedValueOnce(undefined);

    render(
      <AuthView
        initialStep="force_password_change"
        accountEmail="creator@studio.local"
        resolvedTheme="light"
        onChangeTheme={vi.fn()}
        onAuthenticated={vi.fn(async () => undefined)}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /sign out \/ use another account/i }));
    await waitFor(() => {
      expect(mockAuthLogout).toHaveBeenCalledTimes(1);
    });
    expect(await screen.findByRole('heading', { name: /sign in to open music studio/i })).toBeTruthy();
  });

  it('clears Regenerate Recovery Codes inputs and generated codes on close/reopen', async () => {
    const { AppShell } = await import('../components/AppShell');
    const onRegenerateRecoveryCodes = vi.fn(async () => sampleRecoveryCodes);

    render(
      <AppShell
        user={userProfile}
        activeView="create"
        onSelectView={vi.fn()}
        workspaces={[defaultWorkspace]}
        activeWorkspaceId="ws-1"
        onSelectWorkspace={vi.fn()}
        onCreateWorkspace={vi.fn(async () => undefined)}
        worker={null}
        sseConnected={true}
        onShutdownGpu={vi.fn(async () => undefined)}
        themePref="light"
        resolvedTheme="light"
        onChangeTheme={vi.fn()}
        onLogout={vi.fn(async () => undefined)}
        onRegenerateRecoveryCodes={onRegenerateRecoveryCodes}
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
        <div>Body</div>
      </AppShell>,
    );

    // Open, type password + TOTP, close without submitting -> reopened inputs must be empty
    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    fireEvent.click(screen.getByRole('button', { name: /regenerate recovery codes/i }));
    let dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText(/current password/i), {
      target: { value: 'SecretPass123!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/6-digit totp code/i), {
      target: { value: '123456' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /^close$/i }));

    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    fireEvent.click(screen.getByRole('button', { name: /regenerate recovery codes/i }));
    dialog = await screen.findByRole('dialog');
    expect((within(dialog).getByLabelText(/current password/i) as HTMLInputElement).value).toBe('');
    expect((within(dialog).getByLabelText(/6-digit totp code/i) as HTMLInputElement).value).toBe('');

    // Submit to generate codes, close via Done -> reopened modal must not show stale codes
    fireEvent.change(within(dialog).getByLabelText(/current password/i), {
      target: { value: 'SecretPass123!' },
    });
    fireEvent.change(within(dialog).getByLabelText(/6-digit totp code/i), {
      target: { value: '654321' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: /generate new codes/i }));
    await waitFor(() => expect(onRegenerateRecoveryCodes).toHaveBeenCalledTimes(1));
    expect(await within(dialog).findByText('REC1-CODE-TEST')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: /^done$/i }));

    fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
    fireEvent.click(screen.getByRole('button', { name: /regenerate recovery codes/i }));
    dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByText('REC1-CODE-TEST')).toBeNull();
    expect(within(dialog).getByLabelText(/current password/i)).toBeTruthy();
  });

  it('shows clipboard fallback notice inside Change Authenticator Step 3 when clipboard fails', async () => {
    const { AppShell } = await import('../components/AppShell');
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: vi.fn().mockRejectedValue(new Error('NotAllowedError')) },
      configurable: true,
    });

    try {
      render(
        <AppShell
          user={userProfile}
          activeView="create"
          onSelectView={vi.fn()}
          workspaces={[defaultWorkspace]}
          activeWorkspaceId="ws-1"
          onSelectWorkspace={vi.fn()}
          onCreateWorkspace={vi.fn(async () => undefined)}
          worker={null}
          sseConnected={true}
          onShutdownGpu={vi.fn(async () => undefined)}
          themePref="light"
          resolvedTheme="light"
          onChangeTheme={vi.fn()}
          onLogout={vi.fn(async () => undefined)}
          onStartMfaRotate={vi.fn(async () => mockMfaSetup)}
          onConfirmMfaRotate={vi.fn(async () => sampleRecoveryCodes)}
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
          <div>Body</div>
        </AppShell>,
      );

      fireEvent.click(screen.getByRole('button', { name: /user menu/i }));
      fireEvent.click(screen.getByRole('button', { name: /change authenticator \(mfa\)/i }));
      const dialog = await screen.findByRole('dialog');
      fireEvent.change(within(dialog).getByLabelText(/current password/i), {
        target: { value: 'CurrentPass123!' },
      });
      fireEvent.change(within(dialog).getByLabelText(/current 6-digit authenticator code/i), {
        target: { value: '111222' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: /^continue$/i }));
      await within(dialog).findByTestId('mfa-rotate-manual-secret');

      fireEvent.change(within(dialog).getByLabelText(/new 6-digit verification code/i), {
        target: { value: '654321' },
      });
      fireEvent.click(within(dialog).getByRole('button', { name: /verify & replace mfa/i }));
      await within(dialog).findByTestId('mfa-rotate-recovery-codes');

      fireEvent.click(within(dialog).getByRole('button', { name: /copy all/i }));
      expect(await within(dialog).findByRole('alert')).toHaveTextContent(/select and copy.*manually/i);
    } finally {
      Object.defineProperty(navigator, 'clipboard', {
        value: originalClipboard,
        configurable: true,
      });
    }
  });

  it('surfaces error toast when refreshWorkspaceData encounters a failed endpoint', async () => {
    mockAuthMe.mockResolvedValueOnce(userProfile);
    mockTracksList.mockRejectedValueOnce(new Error('Network down'));

    const { App } = await import('../App');
    render(<App />);

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/failed to refresh workspace data.*tracks/i);
  });
});
