/**
 * Studio AppShell implementing Style 6:
 * - Oatmeal-linen Left Nav Rail + Concept B Harmonic Monolith wordmark
 * - Top Bar: Workspace picker (+ create), Live GPU Worker status pill, Drain & Shut Down GPU, Light/Dark toggle, User menu
 * - Sticky Bottom Player: Play/Pause, Prev/Next, scrubber, volume, Audio Device menu, Star toggle, Open in Studio
 */

import React, { useState } from 'react';
import {
  Activity,
  BookOpen,
  Check,
  Command,
  Copy,
  Download,
  FolderPlus,
  Headphones,
  KeyRound,
  Layers,
  Library,
  LogOut,
  Menu,
  Mic,
  Moon,
  Pause,
  Play,
  Power,
  Shield,
  ShieldCheck,
  SkipBack,
  SkipForward,
  Sliders,
  Sparkles,
  Star,
  Sun,
  User as UserIcon,
  Volume2,
  X,
} from 'lucide-react';
import type {
  MFASetupResponse,
  NavView,
  TrackOut,
  UserProfileOut,
  WorkerTelemetry,
  WorkspaceOut,
} from '../types/api';
import type { ResolvedTheme, ThemePreference } from '../utils/theme';
import { formatTimecode } from '../utils/format';
import { OfflineQrCode } from '../utils/qr';
import { BrandMark } from './BrandMark';
import { Slider } from './Slider';
import { AudioDeviceMenu } from './AudioDeviceMenu';
import { ConfirmDialog } from './ConfirmDialog';

export interface AppShellProps {
  user: UserProfileOut;
  activeView: NavView;
  onSelectView: (view: NavView) => void;
  workspaces: WorkspaceOut[];
  activeWorkspaceId: string;
  onSelectWorkspace: (workspaceId: string) => void;
  onCreateWorkspace: (name: string) => Promise<void>;
  worker: WorkerTelemetry | null;
  onDismissWakeError?: () => void;
  sseConnected: boolean;
  onWakeGpu?: () => Promise<void>;
  onShutdownGpu: () => Promise<void>;
  themePref: ThemePreference;
  resolvedTheme: ResolvedTheme;
  onChangeTheme: (pref: ThemePreference) => void;
  onLogout: () => Promise<void>;
  onChangePassword?: (currentPassword: string, newPassword: string, totpCode: string) => Promise<void>;
  onStartMfaRotate?: (password: string, totpCode: string) => Promise<MFASetupResponse>;
  onConfirmMfaRotate?: (newTotpCode: string) => Promise<string[]>;
  onRegenerateRecoveryCodes: (password: string, totpCode: string) => Promise<string[]>;
  // Sticky bottom player state
  currentTrack: TrackOut | null;
  isPlaying: boolean;
  currentTimeSec: number;
  durationSec: number;
  volume: number;
  selectedOutputId: string;
  onTogglePlay: () => void;
  onPrevTrack: () => void;
  onNextTrack: () => void;
  onSeek: (sec: number) => void;
  onVolumeChange: (vol: number) => void;
  onSelectOutputDevice: (deviceId: string) => void;
  onToggleStarCurrent: () => void;
  onOpenCurrentInStudio: () => void;
  onOpenActionsPalette?: () => void;
  children: React.ReactNode;
}

export const AppShell: React.FC<AppShellProps> = ({
  user,
  activeView,
  onSelectView,
  workspaces,
  activeWorkspaceId,
  onSelectWorkspace,
  onCreateWorkspace,
  worker,
  onDismissWakeError,
  sseConnected,
  onWakeGpu,
  onShutdownGpu,
  themePref,
  resolvedTheme,
  onChangeTheme,
  onLogout,
  onChangePassword,
  onStartMfaRotate,
  onConfirmMfaRotate,
  onRegenerateRecoveryCodes,
  currentTrack,
  isPlaying,
  currentTimeSec,
  durationSec,
  volume,
  selectedOutputId,
  onTogglePlay,
  onPrevTrack,
  onNextTrack,
  onSeek,
  onVolumeChange,
  onSelectOutputDevice,
  onToggleStarCurrent,
  onOpenCurrentInStudio,
  onOpenActionsPalette,
  children,
}) => {
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [creatingWs, setCreatingWs] = useState(false);
  const [newWsName, setNewWsName] = useState('');
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const [deviceMenuOpen, setDeviceMenuOpen] = useState(false);
  const [shutdownDialogOpen, setShutdownDialogOpen] = useState(false);
  const [shutdownBusy, setShutdownBusy] = useState(false);
  const [wakeBusy, setWakeBusy] = useState(false);

  // Recovery code regeneration modal state
  const [regenOpen, setRegenOpen] = useState(false);
  const [regenPassword, setRegenPassword] = useState('');
  const [regenTotp, setRegenTotp] = useState('');
  const [regenCodes, setRegenCodes] = useState<string[] | null>(null);
  const [regenError, setRegenError] = useState<string | null>(null);
  const [regenBusy, setRegenBusy] = useState(false);

  // Change password modal state
  const [pwOpen, setPwOpen] = useState(false);
  const [pwCurrent, setPwCurrent] = useState('');
  const [pwNew, setPwNew] = useState('');
  const [pwConfirm, setPwConfirm] = useState('');
  const [pwTotp, setPwTotp] = useState('');
  const [pwError, setPwError] = useState<string | null>(null);
  const [pwSuccess, setPwSuccess] = useState<string | null>(null);
  const [pwBusy, setPwBusy] = useState(false);

  // Change authenticator (MFA rotation) 3-step modal state
  const [mfaRotateOpen, setMfaRotateOpen] = useState(false);
  const [mfaRotateStep, setMfaRotateStep] = useState<1 | 2 | 3>(1);
  const [mfaRotatePassword, setMfaRotatePassword] = useState('');
  const [mfaRotateCurrentTotp, setMfaRotateCurrentTotp] = useState('');
  const [mfaRotateSetup, setMfaRotateSetup] = useState<MFASetupResponse | null>(null);
  const [mfaRotateNewTotp, setMfaRotateNewTotp] = useState('');
  const [mfaRotateRecoveryCodes, setMfaRotateRecoveryCodes] = useState<string[]>([]);
  const [mfaRotateAck, setMfaRotateAck] = useState(false);
  const [mfaRotateCopied, setMfaRotateCopied] = useState(false);
  const [mfaRotateCopyError, setMfaRotateCopyError] = useState<string | null>(null);
  const [mfaRotateError, setMfaRotateError] = useState<string | null>(null);
  const [mfaRotateBusy, setMfaRotateBusy] = useState(false);
  const [mfaRotateCancelledNote, setMfaRotateCancelledNote] = useState<string | null>(null);

  const navItems: Array<{ id: NavView; label: string; icon: React.ReactNode; adminOnly?: boolean }> = [
    { id: 'create', label: 'Create', icon: <Sparkles size={16} /> },
    { id: 'studio', label: 'Studio', icon: <Sliders size={16} /> },
    { id: 'library', label: 'Library', icon: <Library size={16} /> },
    { id: 'seeds', label: 'Seeds & Voices', icon: <Mic size={16} /> },
    { id: 'batches', label: 'Batch Queue', icon: <Layers size={16} /> },
    { id: 'stats', label: 'Stats & Usage', icon: <Activity size={16} /> },
    { id: 'admin', label: 'Admin', icon: <Shield size={16} />, adminOnly: true },
    { id: 'wiki', label: 'Help & Ops Wiki', icon: <BookOpen size={16} /> },
  ];

  const workerStatus =
    worker?.status === 'online' && worker.busy
      ? 'busy'
      : worker?.status || 'offline';
  const gpuPillClass =
    workerStatus === 'online'
      ? 'gpu-pill is-online'
      : workerStatus === 'busy'
        ? 'gpu-pill is-busy'
        : workerStatus === 'draining' || workerStatus === 'waking'
          ? 'gpu-pill is-draining'
          : workerStatus === 'wake_failed'
            ? 'gpu-pill is-offline'
            : 'gpu-pill';

  const gpuPillLabel = (() => {
    if (workerStatus === 'waking') {
      return 'Starting GPU…';
    }
    if (workerStatus === 'wake_failed') {
      return 'GPU Wake Failed';
    }
    if (!worker || workerStatus === 'offline') {
      return 'GPU Offline';
    }
    const autoOff =
      workerStatus === 'online' && worker.auto_shutdown_remaining_sec > 0
        ? ` · Auto-off ${formatTimecode(worker.auto_shutdown_remaining_sec)}`
        : '';
    const stateTxt =
      workerStatus === 'online'
        ? 'Online'
        : workerStatus === 'busy'
          ? 'Busy'
          : 'Draining';
    return `${stateTxt} · ${worker.gpu_model} · ${worker.estimated_cu_session.toFixed(2)} CU${autoOff}`;
  })();

  const handleCreateWsSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newWsName.trim()) return;
    await onCreateWorkspace(newWsName.trim());
    setNewWsName('');
    setCreatingWs(false);
  };

  const handleWakeClick = async () => {
    if (!onWakeGpu || wakeBusy) return;
    setWakeBusy(true);
    try {
      await onWakeGpu();
    } finally {
      setWakeBusy(false);
    }
  };

  const handleConfirmShutdown = async () => {
    setShutdownBusy(true);
    try {
      await onShutdownGpu();
      setShutdownDialogOpen(false);
    } finally {
      setShutdownBusy(false);
    }
  };

  const resetRegenModal = () => {
    setRegenPassword('');
    setRegenTotp('');
    setRegenCodes(null);
    setRegenError(null);
    setRegenBusy(false);
  };

  const handleRegenSubmit = async () => {
    setRegenError(null);
    setRegenBusy(true);
    try {
      const codes = await onRegenerateRecoveryCodes(regenPassword, regenTotp);
      setRegenCodes(codes);
      setRegenPassword('');
      setRegenTotp('');
    } catch (err) {
      setRegenError(err instanceof Error ? err.message : 'Unable to regenerate codes');
    } finally {
      setRegenBusy(false);
    }
  };

  const resetChangePasswordModal = () => {
    setPwCurrent('');
    setPwNew('');
    setPwConfirm('');
    setPwTotp('');
    setPwError(null);
    setPwSuccess(null);
  };

  const handleChangePasswordSubmit = async () => {
    if (pwSuccess) {
      setPwOpen(false);
      resetChangePasswordModal();
      return;
    }
    setPwError(null);
    setPwSuccess(null);
    if (!pwCurrent) {
      setPwError('Current password is required.');
      return;
    }
    if (pwNew.length < 12) {
      setPwError('New password must be at least 12 characters.');
      return;
    }
    if (pwNew !== pwConfirm) {
      setPwError('New passwords do not match.');
      return;
    }
    if (!pwTotp.trim()) {
      setPwError('Current 6-digit authenticator code is required.');
      return;
    }
    if (!onChangePassword) {
      setPwError('Password change is unavailable right now.');
      return;
    }
    setPwBusy(true);
    try {
      await onChangePassword(pwCurrent, pwNew, pwTotp.trim());
      setPwCurrent('');
      setPwNew('');
      setPwConfirm('');
      setPwTotp('');
      setPwSuccess('Password updated successfully.');
    } catch (err) {
      setPwError(err instanceof Error ? err.message : 'Unable to change password');
    } finally {
      setPwBusy(false);
    }
  };

  const resetMfaRotateModal = () => {
    setMfaRotateStep(1);
    setMfaRotatePassword('');
    setMfaRotateCurrentTotp('');
    setMfaRotateSetup(null);
    setMfaRotateNewTotp('');
    setMfaRotateRecoveryCodes([]);
    setMfaRotateAck(false);
    setMfaRotateCopied(false);
    setMfaRotateCopyError(null);
    setMfaRotateError(null);
  };

  const handleCloseMfaRotate = () => {
    if (mfaRotateStep === 2) {
      setMfaRotateCancelledNote(
        'Authenticator change cancelled. Your existing MFA remains active and unchanged.',
      );
    }
    setMfaRotateOpen(false);
    resetMfaRotateModal();
  };

  const handleMfaRotateConfirm = async () => {
    setMfaRotateError(null);
    if (mfaRotateStep === 1) {
      if (!mfaRotatePassword || !mfaRotateCurrentTotp.trim()) {
        setMfaRotateError('Enter your current password and 6-digit authenticator code.');
        return;
      }
      if (!onStartMfaRotate) {
        setMfaRotateError('Authenticator rotation is unavailable right now.');
        return;
      }
      setMfaRotateBusy(true);
      try {
        const setup = await onStartMfaRotate(mfaRotatePassword, mfaRotateCurrentTotp.trim());
        setMfaRotatePassword('');
        setMfaRotateCurrentTotp('');
        setMfaRotateSetup(setup);
        setMfaRotateStep(2);
      } catch (err) {
        setMfaRotateError(err instanceof Error ? err.message : 'Unable to start authenticator rotation');
      } finally {
        setMfaRotateBusy(false);
      }
      return;
    }

    if (mfaRotateStep === 2) {
      if (!mfaRotateNewTotp.trim()) {
        setMfaRotateError('Enter the 6-digit verification code from your new authenticator.');
        return;
      }
      if (!onConfirmMfaRotate) {
        setMfaRotateError('Authenticator rotation is unavailable right now.');
        return;
      }
      setMfaRotateBusy(true);
      try {
        const codes = await onConfirmMfaRotate(mfaRotateNewTotp.trim());
        setMfaRotateNewTotp('');
        setMfaRotateRecoveryCodes(codes);
        setMfaRotateAck(false);
        setMfaRotateCancelledNote(null);
        setMfaRotateStep(3);
      } catch (err) {
        setMfaRotateError(err instanceof Error ? err.message : 'Invalid verification code from new authenticator');
      } finally {
        setMfaRotateBusy(false);
      }
      return;
    }

    setMfaRotateOpen(false);
    resetMfaRotateModal();
  };

  const handleCopyMfaRotateCodes = async () => {
    setMfaRotateCopyError(null);
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
        throw new Error('Clipboard API unavailable');
      }
      await navigator.clipboard.writeText(mfaRotateRecoveryCodes.join('\n'));
      setMfaRotateCopied(true);
      window.setTimeout(() => setMfaRotateCopied(false), 2000);
    } catch {
      setMfaRotateCopied(false);
      setMfaRotateCopyError(
        'Clipboard access is unavailable. Please select and copy the recovery codes manually.',
      );
    }
  };

  const handleDownloadMfaRotateCodes = () => {
    const blob = new Blob(
      [
        `Open Music Studio — Single-Use MFA Recovery Codes\nAccount: ${user.email}\n\n${mfaRotateRecoveryCodes.join('\n')}\n`,
      ],
      { type: 'text/plain;charset=utf-8' },
    );
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'open-music-studio-recovery-codes.txt';
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 5000);
  };

  return (
    <div className="app-shell">
      {/* LEFT OATMEAL-LINEN NAVIGATION RAIL */}
      <aside className={`nav-rail${mobileNavOpen ? ' is-mobile-open' : ''}`} aria-label="Primary studio navigation">
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6 }}>
          <button
            type="button"
            className="rail-wordmark"
            onClick={() => {
              onSelectView('create');
              setMobileNavOpen(false);
            }}
          >
            <BrandMark size={28} />
            <span className="wordmark-stack">
              <span className="wordmark-text">OPEN MUSIC</span>
              <span className="wordmark-sub">Studio</span>
            </span>
          </button>
          {mobileNavOpen && (
            <button
              type="button"
              className="btn btn-icon btn-ghost"
              aria-label="Close navigation"
              onClick={() => setMobileNavOpen(false)}
            >
              <X size={16} />
            </button>
          )}
        </div>

        <nav>
          <ul className="nav-list">
            {navItems
              .filter((item) => !item.adminOnly || user.role === 'admin')
              .map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    className={`nav-btn${activeView === item.id ? ' is-active' : ''}`}
                    aria-current={activeView === item.id ? 'page' : undefined}
                    onClick={() => {
                      onSelectView(item.id);
                      setMobileNavOpen(false);
                    }}
                  >
                    {item.icon}
                    <span>{item.label}</span>
                  </button>
                </li>
              ))}
          </ul>
        </nav>

        <div className="nav-footer">
          <div className="engine-pill">
            <div>Engine: ACE-Step 1.5</div>
            <div>Stems: Demucs htdemucs</div>
            <div>Events: {sseConnected ? 'SSE Live' : 'Reconnecting'}</div>
          </div>
        </div>
      </aside>

      {/* RIGHT STUDIO COLUMN */}
      <div className="studio-column">
        <header className="topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="btn btn-icon mobile-menu-btn"
              aria-label="Open navigation menu"
              onClick={() => setMobileNavOpen((prev) => !prev)}
            >
              <Menu size={16} />
            </button>

            <div className="workspace-picker">
              <label htmlFor="oms-workspace-select" className="sr-only">
                Active workspace
              </label>
              <select
                id="oms-workspace-select"
                className="workspace-select"
                value={activeWorkspaceId}
                onChange={(e) => onSelectWorkspace(e.target.value)}
              >
                {workspaces.map((ws) => (
                  <option key={ws.id} value={ws.id}>
                    {ws.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn btn-icon btn-ghost"
                aria-label="Create workspace"
                title="Create new workspace"
                onClick={() => setCreatingWs((prev) => !prev)}
              >
                <FolderPlus size={15} />
              </button>
            </div>

            {creatingWs && (
              <form onSubmit={(e) => void handleCreateWsSubmit(e)} style={{ display: 'inline-flex', gap: 6 }}>
                <input
                  type="text"
                  className="input"
                  style={{ width: 165, padding: '5px 9px' }}
                  placeholder="New workspace name"
                  aria-label="New workspace name"
                  value={newWsName}
                  onChange={(e) => setNewWsName(e.target.value)}
                  autoFocus
                />
                <button type="submit" className="btn btn-sm btn-primary">
                  Add
                </button>
                <button type="button" className="btn btn-sm" onClick={() => setCreatingWs(false)}>
                  Cancel
                </button>
              </form>
            )}
          </div>

          <div className="topbar-right">
            {onOpenActionsPalette && (
              <button
                type="button"
                className="btn btn-sm"
                data-testid="actions-palette-btn"
                aria-label="Open actions command palette"
                title="Actions & slash commands (/ or Cmd+K)"
                onClick={onOpenActionsPalette}
              >
                <Command size={13} />
                <span>Actions</span>
                <kbd className="mono" style={{ fontSize: 10.5, opacity: 0.7 }}>/</kbd>
              </button>
            )}

            <div className={gpuPillClass} data-testid="gpu-status-pill" title="GPU Worker Telemetry">
              <span className="status-dot" aria-hidden="true" />
              <span>{gpuPillLabel}</span>
            </div>

            {user.role === 'admin' &&
              onWakeGpu &&
              (workerStatus === 'offline' || workerStatus === 'wake_failed') && (
                <button
                  type="button"
                  className="btn btn-sm"
                  data-testid="wake-gpu-btn"
                  disabled={wakeBusy}
                  onClick={() => void handleWakeClick()}
                >
                  <Power size={13} />
                  <span>{wakeBusy ? 'Waking…' : 'Wake GPU'}</span>
                </button>
              )}

            {user.role === 'admin' && (
              <button
                type="button"
                className="btn btn-sm btn-tint-accent"
                disabled={
                  workerStatus === 'offline' ||
                  workerStatus === 'draining' ||
                  workerStatus === 'waking' ||
                  workerStatus === 'wake_failed'
                }
                onClick={() => setShutdownDialogOpen(true)}
              >
                <Power size={13} />
                <span>Drain &amp; Shut Down GPU</span>
              </button>
            )}

            <div className="theme-toggle" role="group" aria-label="Color theme">
              <button
                type="button"
                className={`theme-toggle-btn${resolvedTheme === 'light' && themePref !== 'dark' ? ' is-active' : ''}`}
                aria-pressed={resolvedTheme === 'light'}
                onClick={() => onChangeTheme('light')}
              >
                <Sun size={13} />
                <span>Light</span>
              </button>
              <button
                type="button"
                className={`theme-toggle-btn${resolvedTheme === 'dark' ? ' is-active' : ''}`}
                aria-pressed={resolvedTheme === 'dark'}
                onClick={() => onChangeTheme('dark')}
              >
                <Moon size={13} />
                <span>Dark</span>
              </button>
            </div>

            <div className="user-menu-wrap">
              <button
                type="button"
                className="btn btn-sm"
                aria-expanded={userMenuOpen}
                aria-label="User menu"
                onClick={() => setUserMenuOpen((prev) => !prev)}
              >
                <UserIcon size={14} />
                <span>{user.display_name}</span>
              </button>

              {userMenuOpen && (
                <div className="user-menu-pop">
                  <div style={{ padding: '4px 6px' }}>
                    <div style={{ fontWeight: 600, fontSize: 13 }}>{user.display_name}</div>
                    <div style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{user.email}</div>
                    <span className="badge badge-slate" style={{ marginTop: 4 }}>
                      {user.role}
                    </span>
                  </div>
                  <hr style={{ border: 0, borderTop: '1px solid var(--border)', margin: '4px 0' }} />
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    style={{ justifyContent: 'flex-start' }}
                    onClick={() => {
                      setUserMenuOpen(false);
                      resetChangePasswordModal();
                      setPwOpen(true);
                    }}
                  >
                    <KeyRound size={14} />
                    <span>Change Password</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    style={{ justifyContent: 'flex-start' }}
                    onClick={() => {
                      setUserMenuOpen(false);
                      resetMfaRotateModal();
                      setMfaRotateCancelledNote(null);
                      setMfaRotateOpen(true);
                    }}
                  >
                    <ShieldCheck size={14} />
                    <span>Change Authenticator (MFA)</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    style={{ justifyContent: 'flex-start' }}
                    onClick={() => {
                      setUserMenuOpen(false);
                      resetRegenModal();
                      setRegenOpen(true);
                    }}
                  >
                    <Shield size={14} />
                    <span>Regenerate Recovery Codes</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    style={{ justifyContent: 'flex-start', color: 'var(--danger)' }}
                    onClick={() => {
                      setUserMenuOpen(false);
                      void onLogout();
                    }}
                  >
                    <LogOut size={14} />
                    <span>Log Out</span>
                  </button>
                </div>
              )}
            </div>
          </div>
        </header>

        <main className="main-stage">
          {mfaRotateCancelledNote && (
            <div
              className="banner banner-warn"
              role="status"
              data-testid="mfa-rotate-cancelled-banner"
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 10,
                marginBottom: 14,
              }}
            >
              <span>{mfaRotateCancelledNote}</span>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                aria-label="Dismiss authenticator notice"
                onClick={() => setMfaRotateCancelledNote(null)}
              >
                <X size={14} />
              </button>
            </div>
          )}
          {workerStatus === 'waking' && (
            <div
              role="status"
              aria-live="polite"
              data-testid="gpu-waking-banner"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 10,
                padding: '10px 14px',
                marginBottom: 14,
                borderRadius: 10,
                border: '1px solid var(--border)',
                background: 'var(--bg-elevated)',
                fontSize: 13,
              }}
            >
              <span className="status-dot" aria-hidden="true" style={{ background: 'var(--accent)' }} />
              <span>
                <strong>Starting cloud GPU runtime…</strong> First track takes about 2–4 minutes while packages and model weights load. Your job is queued and will start automatically.
              </span>
            </div>
          )}
          {workerStatus === 'wake_failed' && (
            <div
              role="alert"
              aria-live="assertive"
              data-testid="gpu-wake-failed-banner"
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
                padding: '10px 14px',
                marginBottom: 14,
                borderRadius: 10,
                border: '1px solid var(--danger)',
                background: 'var(--bg-elevated)',
                color: 'var(--danger)',
                fontSize: 13,
              }}
            >
              <span>
                <strong>Cloud GPU auto-wake failed.</strong>{' '}
                {user.role === 'admin'
                  ? 'Google Colab may still be finishing a recent shutdown — try waking the GPU again. Check open-music-studio-app server logs or Colab OAuth settings if it keeps failing.'
                  : 'The cloud GPU is temporarily unavailable. Please try again later or contact your studio admin.'}
              </span>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
                {user.role === 'admin' && onWakeGpu && (
                  <button
                    type="button"
                    className="btn btn-sm"
                    data-testid="retry-wake-gpu-btn"
                    disabled={wakeBusy}
                    onClick={() => void handleWakeClick()}
                  >
                    <Power size={13} />
                    <span>{wakeBusy ? 'Waking…' : 'Retry Wake GPU'}</span>
                  </button>
                )}
                {onDismissWakeError && (
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    aria-label="Dismiss GPU wake error"
                    onClick={onDismissWakeError}
                  >
                    <X size={14} />
                    <span>Dismiss</span>
                  </button>
                )}
              </div>
            </div>
          )}
          {children}
        </main>
      </div>

      {/* STICKY BOTTOM AUDIO PLAYER */}
      <footer className="player-bar" aria-label="Audio transport player">
        <div className="player-meta">
          <div style={{ minWidth: 0, flex: 1 }}>
            <div className="player-title">
              {currentTrack ? currentTrack.title : 'No track loaded'}
            </div>
            <div className="player-sub">
              {currentTrack
                ? `${currentTrack.operation} · ${currentTrack.bpm ? `${currentTrack.bpm} BPM · ` : ''}${currentTrack.engine_id}`
                : 'Select a track from Create, Studio, or Library to play'}
            </div>
          </div>
          {currentTrack && (
            <button
              type="button"
              className="btn btn-icon btn-ghost"
              aria-label={currentTrack.is_starred ? 'Unstar track' : 'Star track'}
              aria-pressed={currentTrack.is_starred}
              onClick={onToggleStarCurrent}
            >
              <Star
                size={16}
                fill={currentTrack.is_starred ? 'var(--accent)' : 'none'}
                color={currentTrack.is_starred ? 'var(--accent)' : 'currentColor'}
              />
            </button>
          )}
        </div>

        <div className="player-transport">
          <div className="player-controls">
            <button
              type="button"
              className="btn btn-icon btn-ghost"
              aria-label="Previous track"
              disabled={!currentTrack}
              onClick={onPrevTrack}
            >
              <SkipBack size={15} />
            </button>
            <button
              type="button"
              className="btn btn-icon btn-primary"
              aria-label={isPlaying ? 'Pause playback' : 'Play track'}
              disabled={!currentTrack}
              onClick={onTogglePlay}
            >
              {isPlaying ? <Pause size={15} /> : <Play size={15} />}
            </button>
            <button
              type="button"
              className="btn btn-icon btn-ghost"
              aria-label="Next track"
              disabled={!currentTrack}
              onClick={onNextTrack}
            >
              <SkipForward size={15} />
            </button>
          </div>
          <div className="player-scrub-row mono">
            <span>{formatTimecode(currentTimeSec)}</span>
            <Slider
              value={currentTimeSec}
              min={0}
              max={Math.max(durationSec, 1)}
              step={0.1}
              disabled={!currentTrack}
              ariaLabel="Playback timeline scrubber"
              onChange={onSeek}
            />
            <span>{formatTimecode(durationSec)}</span>
          </div>
        </div>

        <div className="player-right">
          <Volume2 size={15} style={{ color: 'var(--fg-muted)', flexShrink: 0 }} aria-hidden="true" />
          <div style={{ width: 84 }}>
            <Slider
              value={volume}
              min={0}
              max={1}
              step={0.01}
              tone="slate"
              ariaLabel="Master volume"
              onChange={onVolumeChange}
            />
          </div>

          <button
            type="button"
            className="btn btn-sm"
            aria-label="Audio output devices"
            aria-expanded={deviceMenuOpen}
            onClick={() => setDeviceMenuOpen((prev) => !prev)}
          >
            <Headphones size={14} />
          </button>

          {currentTrack && (
            <button type="button" className="btn btn-sm btn-slate" onClick={onOpenCurrentInStudio}>
              Open in Studio
            </button>
          )}

          {deviceMenuOpen && (
            <AudioDeviceMenu
              selectedOutputId={selectedOutputId}
              onSelectOutput={onSelectOutputDevice}
              onClose={() => setDeviceMenuOpen(false)}
            />
          )}
        </div>
      </footer>

      {/* NATIVE <dialog> FOR DRAIN & SHUT DOWN GPU */}
      <ConfirmDialog
        open={shutdownDialogOpen}
        title="Drain & Shut Down GPU Worker?"
        confirmLabel="Drain & Shut Down"
        confirmTone="danger"
        busy={shutdownBusy}
        onConfirm={handleConfirmShutdown}
        onClose={() => setShutdownDialogOpen(false)}
      >
        <p style={{ margin: 0, color: 'var(--fg-muted)' }}>
          The worker will stop claiming new jobs, finish any in-flight upload cleanly, and release its
          GPU runtime to prevent Compute Unit (CU) burn.
        </p>
      </ConfirmDialog>

      {/* NATIVE <dialog> FOR REGENERATE RECOVERY CODES */}
      <ConfirmDialog
        open={regenOpen}
        title="Regenerate MFA Recovery Codes"
        confirmLabel={regenCodes ? 'Done' : 'Generate New Codes'}
        cancelLabel="Close"
        confirmTone="primary"
        busy={regenBusy}
        onConfirm={() => {
          if (regenCodes) {
            setRegenOpen(false);
            resetRegenModal();
          } else {
            void handleRegenSubmit();
          }
        }}
        onClose={() => {
          setRegenOpen(false);
          resetRegenModal();
        }}
      >
        {regenCodes ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <p style={{ margin: 0, fontSize: 13 }}>
              Save these 10 single-use recovery codes now. Previous unused codes have been invalidated.
            </p>
            <div className="recovery-grid">
              {regenCodes.map((c) => (
                <div key={c} className="recovery-code">
                  {c}
                </div>
              ))}
            </div>
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <p style={{ margin: 0, fontSize: 13, color: 'var(--fg-muted)' }}>
              Enter your password and a current 6-digit authenticator code to issue 10 fresh recovery codes.
            </p>
            {regenError && <div className="banner banner-error">{regenError}</div>}
            <label className="field">
              <span className="field-label">Current Password</span>
              <input
                type="password"
                className="input"
                value={regenPassword}
                onChange={(e) => setRegenPassword(e.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">6-Digit TOTP Code</span>
              <input
                type="text"
                inputMode="numeric"
                className="input mono"
                value={regenTotp}
                onChange={(e) => setRegenTotp(e.target.value)}
              />
            </label>
          </div>
        )}
      </ConfirmDialog>

      {/* NATIVE <dialog> FOR CHANGE PASSWORD */}
      <ConfirmDialog
        open={pwOpen}
        title="Change Password"
        confirmLabel={pwSuccess ? 'Done' : 'Update Password'}
        cancelLabel="Close"
        confirmTone="primary"
        busy={pwBusy}
        onConfirm={handleChangePasswordSubmit}
        onClose={() => {
          setPwOpen(false);
          resetChangePasswordModal();
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          {pwSuccess ? (
            <div className="banner banner-ok" role="status">
              {pwSuccess}
            </div>
          ) : (
            <>
              <p style={{ margin: 0, fontSize: 13, color: 'var(--fg-muted)' }}>
                Confirm your current password and authenticator code to set a new password.
              </p>
              {pwError && (
                <div className="banner banner-error" role="alert">
                  {pwError}
                </div>
              )}
              <label className="field">
                <span className="field-label">Current Password</span>
                <input
                  type="password"
                  className="input"
                  autoComplete="current-password"
                  value={pwCurrent}
                  onChange={(e) => setPwCurrent(e.target.value)}
                />
              </label>
              <div className="field">
                <label className="field">
                  <span className="field-label">New Password</span>
                  <input
                    type="password"
                    className="input"
                    autoComplete="new-password"
                    minLength={12}
                    value={pwNew}
                    onChange={(e) => setPwNew(e.target.value)}
                  />
                </label>
                <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>
                  Minimum 12 characters with uppercase, lowercase, and a digit.
                </span>
              </div>
              <label className="field">
                <span className="field-label">Confirm New Password</span>
                <input
                  type="password"
                  className="input"
                  autoComplete="new-password"
                  minLength={12}
                  value={pwConfirm}
                  onChange={(e) => setPwConfirm(e.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">6-Digit Authenticator Code</span>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  className="input mono"
                  placeholder="000000"
                  value={pwTotp}
                  onChange={(e) => setPwTotp(e.target.value)}
                />
              </label>
            </>
          )}
        </div>
      </ConfirmDialog>

      {/* NATIVE <dialog> FOR 3-STEP CHANGE AUTHENTICATOR (MFA) */}
      <ConfirmDialog
        open={mfaRotateOpen}
        title={
          mfaRotateStep === 1
            ? 'Change Authenticator (MFA) — Step 1 of 3'
            : mfaRotateStep === 2
              ? 'Change Authenticator (MFA) — Step 2 of 3'
              : 'Change Authenticator (MFA) — Step 3 of 3'
        }
        confirmLabel={
          mfaRotateStep === 1
            ? 'Continue'
            : mfaRotateStep === 2
              ? 'Verify & Replace MFA'
              : 'Done'
        }
        cancelLabel={mfaRotateStep === 3 ? 'Close' : 'Cancel'}
        confirmTone="primary"
        confirmDisabled={mfaRotateStep === 3 && !mfaRotateAck}
        busy={mfaRotateBusy}
        onConfirm={handleMfaRotateConfirm}
        onClose={handleCloseMfaRotate}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          {mfaRotateError && (
            <div className="banner banner-error" role="alert">
              {mfaRotateError}
            </div>
          )}

          {mfaRotateStep === 1 && (
            <>
              <p style={{ margin: 0, fontSize: 13, color: 'var(--fg-muted)' }}>
                Verify your current password and active 6-digit authenticator code to generate a replacement secret.
              </p>
              <label className="field">
                <span className="field-label">Current Password</span>
                <input
                  type="password"
                  className="input"
                  autoComplete="current-password"
                  value={mfaRotatePassword}
                  onChange={(e) => setMfaRotatePassword(e.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">Current 6-Digit Authenticator Code</span>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  className="input mono"
                  placeholder="000000"
                  value={mfaRotateCurrentTotp}
                  onChange={(e) => setMfaRotateCurrentTotp(e.target.value)}
                />
              </label>
            </>
          )}

          {mfaRotateStep === 2 && mfaRotateSetup && (
            <>
              <p style={{ margin: 0, fontSize: 13, color: 'var(--fg-muted)' }}>
                Scan this new offline QR code or enter the Base32 secret manually, then verify with a 6-digit code from your new authenticator. Cancelling before verification leaves your existing MFA intact.
              </p>
              <div className="qr-box">
                <OfflineQrCode value={mfaRotateSetup.otpauth_uri} size={184} />
              </div>
              <div className="field">
                <span className="field-label">New Manual Base32 Secret</span>
                <div
                  className="recovery-code"
                  data-testid="mfa-rotate-manual-secret"
                  style={{ textAlign: 'left', wordBreak: 'break-all', padding: '9px 11px' }}
                >
                  {mfaRotateSetup.secret_manual}
                </div>
              </div>
              <label className="field">
                <span className="field-label">New 6-Digit Verification Code</span>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  className="input mono"
                  placeholder="123456"
                  value={mfaRotateNewTotp}
                  onChange={(e) => setMfaRotateNewTotp(e.target.value)}
                />
              </label>
            </>
          )}

          {mfaRotateStep === 3 && (
            <>
              <p style={{ margin: 0, fontSize: 13 }}>
                Your authenticator has been updated. Save these 10 fresh single-use recovery codes now — previous codes have been invalidated.
              </p>
              {mfaRotateCopyError && (
                <div className="banner banner-warn" role="alert">
                  {mfaRotateCopyError}
                </div>
              )}
              <div className="recovery-grid" data-testid="mfa-rotate-recovery-codes">
                {mfaRotateRecoveryCodes.map((code) => (
                  <div key={code} className="recovery-code">
                    {code}
                  </div>
                ))}
              </div>
              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  type="button"
                  className="btn btn-sm"
                  style={{ flex: 1 }}
                  onClick={() => void handleCopyMfaRotateCodes()}
                >
                  {mfaRotateCopied ? <Check size={14} /> : <Copy size={14} />}
                  <span>{mfaRotateCopied ? 'Copied' : 'Copy All'}</span>
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  style={{ flex: 1 }}
                  onClick={handleDownloadMfaRotateCodes}
                >
                  <Download size={14} />
                  <span>Download .txt</span>
                </button>
              </div>
              <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, cursor: 'pointer' }}>
                <input
                  type="checkbox"
                  checked={mfaRotateAck}
                  onChange={(e) => setMfaRotateAck(e.target.checked)}
                />
                <span>I have safely stored these 10 recovery codes.</span>
              </label>
            </>
          )}
        </div>
      </ConfirmDialog>
    </div>
  );
};
