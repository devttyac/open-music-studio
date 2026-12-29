/** Root Open Music Studio application shell, auth/MFA gate, SSE live sync, and persistent audio playback. */

import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  ApiError,
  api,
  setUnauthorizedHandler,
  subscribeStudioEvents,
} from './api/client';
import {
  applyAudioOutputSink,
  getOrUnlockAudioContext,
} from './audio/engine';
import type {
  AudioSeedOut,
  JobOut,
  NavView,
  TrackOut,
  TutorialItemOut,
  UserProfileOut,
  WorkerTelemetry,
  WorkspaceOut,
} from './types/api';
import {
  type ResolvedTheme,
  type ThemePreference,
  applyThemePreference,
  getStoredThemePreference,
  subscribeThemeChanges,
} from './utils/theme';
import { AppShell } from './components/AppShell';
import {
  ActionPalette,
  type StudioActionId,
  loadPinnedActionIds,
  savePinnedActionIds,
} from './components/ActionPalette';
import { TutorialPopupPlayer } from './components/TutorialPopupPlayer';
import { type AuthStep, AuthView } from './views/AuthView';
import { CreateView } from './views/CreateView';
import { StudioView } from './views/StudioView';
import { LibraryView } from './views/LibraryView';
import { SeedsVoicesView } from './views/SeedsVoicesView';
import { BatchQueueView } from './views/BatchQueueView';
import { StatsView } from './views/StatsView';
import { AdminView } from './views/AdminView';
import { WikiView } from './views/WikiView';

function makePendingWorker(
  prev: WorkerTelemetry | null,
  nextStatus: 'waking' | 'wake_failed',
  provider?: string,
): WorkerTelemetry {
  return {
    worker_id: prev?.worker_id || `${provider || 'serverless'}-pending`,
    gpu_model: prev?.gpu_model || 'L4',
    status: nextStatus,
    busy: false,
    active_job_id: null,
    vram_used_mb: prev?.vram_used_mb || 0,
    vram_total_mb: prev?.vram_total_mb || 0,
    uptime_sec: 0,
    idle_sec: 0,
    idle_shutdown_minutes: prev?.idle_shutdown_minutes || 1,
    auto_shutdown_remaining_sec: 0,
    estimated_cu_session: prev?.estimated_cu_session || 0,
    shutdown_requested: false,
    last_seen_at: new Date().toISOString(),
  };
}

export const App: React.FC = () => {
  // Theme state (Light / Dark / System)
  const [themePref, setThemePref] = useState<ThemePreference>(() => getStoredThemePreference());
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>(() =>
    applyThemePreference(getStoredThemePreference(), false),
  );

  // Auth & User state
  const [booting, setBooting] = useState(true);
  const [user, setUser] = useState<UserProfileOut | null>(null);
  const [authStep, setAuthStep] = useState<AuthStep>('login');
  const [authEmail, setAuthEmail] = useState('');

  // Studio navigation & workspace state
  const [activeView, setActiveView] = useState<NavView>('create');
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([]);
  const [activeWorkspaceId, setActiveWorkspaceId] = useState<string>('');
  const [tracks, setTracks] = useState<TrackOut[]>([]);
  const [jobs, setJobs] = useState<JobOut[]>([]);
  const [seeds, setSeeds] = useState<AudioSeedOut[]>([]);
  const [worker, setWorker] = useState<WorkerTelemetry | null>(null);
  const [sseConnected, setSseConnected] = useState(false);
  const [batchRefreshSignal, setBatchRefreshSignal] = useState(0);

  // Cross-view selection state
  const [studioTrackId, setStudioTrackId] = useState<string | null>(null);
  const [vocalTuneFocusSeq, setVocalTuneFocusSeq] = useState(0);
  const [preselectedSeedId, setPreselectedSeedId] = useState<string | null>(null);

  // Actions palette & pinned shortcuts state
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [activeTutorial, setActiveTutorial] = useState<TutorialItemOut | null>(null);
  const [tutorialPauseSignal, setTutorialPauseSignal] = useState(0);
  const [pinnedActionIds, setPinnedActionIds] = useState<StudioActionId[]>(() => loadPinnedActionIds());
  const [actionToast, setActionToast] = useState<{ message: string; tone: 'ok' | 'error' } | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  // Persistent Sticky Bottom Master Player
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [currentTrack, setCurrentTrack] = useState<TrackOut | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);
  const [currentTimeSec, setCurrentTimeSec] = useState(0);
  const [durationSec, setDurationSec] = useState(0);
  const [volume, setVolume] = useState(0.9);
  const [selectedOutputId, setSelectedOutputId] = useState('');

  // Sync theme changes across tabs & OS preference changes
  useEffect(() => {
    return subscribeThemeChanges((pref, resolved) => {
      setThemePref(pref);
      setResolvedTheme(resolved);
    });
  }, []);

  const handleChangeTheme = useCallback((pref: ThemePreference) => {
    const resolved = applyThemePreference(pref, true);
    setThemePref(pref);
    setResolvedTheme(resolved);
  }, []);

  const resetSessionState = useCallback(() => {
    const audio = audioRef.current;
    if (audio) {
      audio.pause();
      audio.removeAttribute('src');
      audio.load();
    }
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
      toastTimerRef.current = null;
    }
    setUser(null);
    setActiveView('create');
    setAuthStep('login');
    setAuthEmail('');
    setWorkspaces([]);
    setActiveWorkspaceId('');
    setTracks([]);
    setJobs([]);
    setSeeds([]);
    setWorker(null);
    setSseConnected(false);
    setStudioTrackId(null);
    setVocalTuneFocusSeq(0);
    setPreselectedSeedId(null);
    setCurrentTrack(null);
    setIsPlaying(false);
    setCurrentTimeSec(0);
    setDurationSec(0);
    setPaletteOpen(false);
    setActiveTutorial(null);
    setTutorialPauseSignal(0);
    setActionToast(null);
  }, []);

  // Global 401 unauthorized hook
  useEffect(() => {
    setUnauthorizedHandler(() => {
      resetSessionState();
    });
    return () => setUnauthorizedHandler(null);
  }, [resetSessionState]);

  useEffect(() => {
    return () => {
      if (toastTimerRef.current !== null) {
        window.clearTimeout(toastTimerRef.current);
      }
    };
  }, []);

  const showActionToast = useCallback((message: string, tone: 'ok' | 'error' = 'ok') => {
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    setActionToast({ message, tone });
    toastTimerRef.current = window.setTimeout(() => {
      setActionToast(null);
      toastTimerRef.current = null;
    }, 5000);
  }, []);

  // Fetch workspaces & studio data once MFA-verified
  const refreshWorkspaceData = useCallback(
    async (wsId?: string) => {
      const targetWs = wsId || activeWorkspaceId;
      if (!targetWs) return;
      const [tracksRes, jobsRes, seedsRes, statsSettled] = await Promise.allSettled([
        api.tracks.list({ workspace_id: targetWs, limit: 100 }),
        api.jobs.list({ workspace_id: targetWs, limit: 50 }),
        api.seeds.list(),
        api.stats.me(),
      ]);

      const failedSections: string[] = [];

      if (tracksRes.status === 'fulfilled') {
        const trackList = tracksRes.value;
        setTracks(trackList);
        setCurrentTrack((prev) => {
          if (!prev) return prev;
          const fresh = trackList.find((t) => t.id === prev.id);
          return fresh || prev;
        });
      } else {
        failedSections.push('tracks');
      }

      if (jobsRes.status === 'fulfilled') {
        setJobs(jobsRes.value);
      } else {
        failedSections.push('jobs');
      }

      if (seedsRes.status === 'fulfilled') {
        setSeeds(seedsRes.value);
      } else {
        failedSections.push('seeds');
      }

      if (statsSettled.status === 'fulfilled') {
        const statsRes = statsSettled.value;
        const primaryWorker =
          statsRes.workers.find((w) => w.status !== 'offline') || statsRes.workers[0] || null;
        if (primaryWorker && primaryWorker.status !== 'offline') {
          setWorker(primaryWorker);
        } else {
          setWorker((prev) =>
            prev?.status === 'waking' || prev?.status === 'wake_failed' ? prev : primaryWorker,
          );
        }
      } else {
        failedSections.push('stats');
      }

      if (failedSections.length > 0) {
        showActionToast(
          `Failed to refresh workspace data (${failedSections.join(', ')}). Showing last loaded state.`,
          'error',
        );
      }
    },
    [activeWorkspaceId, showActionToast],
  );

  const bootstrapSession = useCallback(async () => {
    setBooting(true);
    try {
      const me = await api.auth.me();
      setAuthEmail(me.email);
      if (!me.mfa_enabled) {
        setUser(null);
        setAuthStep('mfa_enroll');
        return;
      }
      if (!me.mfa_verified) {
        setUser(null);
        setAuthStep('mfa_verify');
        return;
      }
      if (me.must_change_password) {
        setUser(null);
        setAuthStep('force_password_change');
        return;
      }
      if (me.role !== 'admin') {
        setActiveView((prev) => (prev === 'admin' ? 'create' : prev));
      }
      setUser(me);
      const wsList = await api.workspaces.list();
      setWorkspaces(wsList);
      const defaultWs = wsList.find((w) => w.is_default) || wsList[0];
      if (defaultWs) {
        setActiveWorkspaceId(defaultWs.id);
        await refreshWorkspaceData(defaultWs.id);
      }
    } catch {
      setUser(null);
      setAuthStep('login');
    } finally {
      setBooting(false);
    }
  }, [refreshWorkspaceData]);

  useEffect(() => {
    void bootstrapSession();
  }, []);

  // Reload workspace feed when active workspace changes
  useEffect(() => {
    if (user && activeWorkspaceId) {
      void refreshWorkspaceData(activeWorkspaceId);
    }
  }, [user, activeWorkspaceId, refreshWorkspaceData]);

  // Subscribe to SSE live events when authenticated
  useEffect(() => {
    if (!user || !activeWorkspaceId) return;
    const unsub = subscribeStudioEvents({
      onConnectionChange: setSseConnected,
      onJobUpdate: () => {
        void refreshWorkspaceData(activeWorkspaceId);
      },
      onBatchUpdate: () => {
        setBatchRefreshSignal((n) => n + 1);
        void refreshWorkspaceData(activeWorkspaceId);
      },
      onWorkerStatus: (payload) => {
        const evt = payload as { status?: string; provider?: string } | undefined;
        if (evt?.status === 'waking') {
          setWorker((prev) => makePendingWorker(prev, 'waking', evt?.provider));
          return;
        }
        if (evt?.status === 'wake_failed') {
          setWorker((prev) => makePendingWorker(prev, 'wake_failed', evt?.provider));
          return;
        }
        api.stats
          .me()
          .then((s) => {
            const w = s.workers.find((x) => x.status !== 'offline') || s.workers[0] || null;
            if (w && w.status !== 'offline') {
              setWorker(w);
            } else {
              setWorker((prev) =>
                prev?.status === 'waking' || prev?.status === 'wake_failed' ? prev : w,
              );
            }
          })
          .catch(() => undefined);
      },
    });
    return unsub;
  }, [user, activeWorkspaceId, refreshWorkspaceData]);

  // Periodic light worker telemetry heartbeat refresh (every 20s)
  useEffect(() => {
    if (!user) return;
    const id = window.setInterval(() => {
      api.stats
        .me()
        .then((s) => {
          const w = s.workers.find((x) => x.status !== 'offline') || s.workers[0] || null;
          if (w && w.status !== 'offline') {
            setWorker(w);
          } else {
            setWorker((prev) =>
              prev?.status === 'waking' || prev?.status === 'wake_failed' ? prev : w,
            );
          }
        })
        .catch(() => undefined);
    }, 20_000);
    return () => window.clearInterval(id);
  }, [user]);

  // Master <audio> element event wiring
  useEffect(() => {
    const el = audioRef.current;
    if (!el) return;
    el.volume = volume;
  }, [volume]);

  const playTrack = useCallback((track: TrackOut, overrideUrl?: string) => {
    try {
      getOrUnlockAudioContext();
    } catch {
      // Ignore if AudioContext unavailable in headless test environments
    }
    setCurrentTrack(track);
    const el = audioRef.current;
    if (!el) return;
    const src = overrideUrl || api.tracks.audioUrl(track.id, 'wav');
    if (el.getAttribute('src') !== src) {
      el.src = src;
    }
    setTutorialPauseSignal((n) => n + 1);
    el.play()
      .then(() => setIsPlaying(true))
      .catch(() => setIsPlaying(false));
  }, []);

  const handleTogglePlay = useCallback(() => {
    const el = audioRef.current;
    if (!el || !currentTrack) return;
    try {
      getOrUnlockAudioContext();
    } catch {
      // Ignore
    }
    if (el.paused) {
      setTutorialPauseSignal((n) => n + 1);
      el.play()
        .then(() => setIsPlaying(true))
        .catch(() => setIsPlaying(false));
    } else {
      el.pause();
      setIsPlaying(false);
    }
  }, [currentTrack]);

  const handleSeekMaster = useCallback((sec: number) => {
    const el = audioRef.current;
    if (!el) return;
    el.currentTime = Math.max(0, sec);
    setCurrentTimeSec(sec);
  }, []);

  const handlePrevNextTrack = useCallback(
    (delta: -1 | 1) => {
      if (!currentTrack || tracks.length === 0) return;
      const idx = tracks.findIndex((t) => t.id === currentTrack.id);
      if (idx === -1) return;
      const nextIdx = (idx + delta + tracks.length) % tracks.length;
      playTrack(tracks[nextIdx]);
    },
    [currentTrack, tracks, playTrack],
  );

  const handleSelectOutputDevice = useCallback(async (deviceId: string) => {
    setSelectedOutputId(deviceId);
    await applyAudioOutputSink(audioRef.current, deviceId);
  }, []);

  const handleToggleStar = useCallback(
    async (track: TrackOut) => {
      const updated = await api.tracks.update(track.id, { is_starred: !track.is_starred });
      setTracks((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
      setCurrentTrack((prev) => (prev && prev.id === updated.id ? updated : prev));
    },
    [],
  );

  const handleCreateWorkspace = useCallback(async (name: string) => {
    const created = await api.workspaces.create(name);
    setWorkspaces((prev) => [...prev, created]);
    setActiveWorkspaceId(created.id);
  }, []);

  const handleLogout = useCallback(async () => {
    try {
      await api.auth.logout();
    } finally {
      resetSessionState();
    }
  }, [resetSessionState]);

  const handleConsumeVocalTuneFocus = useCallback(() => {
    setVocalTuneFocusSeq(0);
  }, []);

  const handleOpenInStudio = useCallback((trackId: string) => {
    setVocalTuneFocusSeq(0);
    setStudioTrackId(trackId);
    setActiveView('studio');
  }, []);

  const handleUseSeedForCover = useCallback((seedId: string) => {
    setPreselectedSeedId(seedId);
    setActiveView('create');
  }, []);

  const activePaletteTrack =
    (studioTrackId ? tracks.find((t) => t.id === studioTrackId) : null) ||
    currentTrack ||
    tracks[0] ||
    null;

  // Global `/` and `Cmd/Ctrl+K` shortcut for the Actions command palette
  useEffect(() => {
    if (!user) return;
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName?.toUpperCase() || '';
      const isEditable =
        tag === 'INPUT' ||
        tag === 'TEXTAREA' ||
        tag === 'SELECT' ||
        Boolean(target?.isContentEditable);
      const otherDialogOpen =
        !paletteOpen && Boolean(document.querySelector('[role="dialog"], dialog[open]'));
      if (otherDialogOpen) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
      } else if (e.key === '/' && !isEditable && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        setPaletteOpen(true);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [user, paletteOpen]);

  const handleTogglePinAction = useCallback((actionId: StudioActionId) => {
    setPinnedActionIds((prev) => {
      const next = prev.includes(actionId) ? prev.filter((id) => id !== actionId) : [...prev, actionId];
      savePinnedActionIds(next);
      return next;
    });
  }, []);

  const handleShutdownGpu = useCallback(async () => {
    if (user?.role !== 'admin') {
      showActionToast('Only administrators can shut down the GPU worker.', 'error');
      return;
    }
    try {
      await api.admin.shutdownWorker(worker?.worker_id);
      const s = await api.stats.me().catch(() => null);
      if (s) {
        const w = s.workers.find((x) => x.status !== 'offline') || s.workers[0] || null;
        setWorker(w);
      }
      showActionToast('GPU drain & shutdown requested.', 'ok');
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        showActionToast('GPU control is disabled on the external guest listener. Use the private studio URL.', 'error');
        return;
      }
      showActionToast('Unable to shut down the GPU worker. Check server logs.', 'error');
    }
  }, [showActionToast, user, worker]);

  const handleWakeGpu = useCallback(async () => {
    if (user?.role !== 'admin') {
      showActionToast('Only administrators can wake the GPU worker.', 'error');
      return;
    }
    try {
      const res = await api.workerControl.wake();
      if (res.status === 'already_online') {
        const s = await api.stats.me().catch(() => null);
        if (s) {
          const w = s.workers.find((x) => x.status !== 'offline') || s.workers[0] || null;
          setWorker(w);
        }
        return;
      }
      if (
        res.triggered ||
        res.status === 'dispatched' ||
        res.status === 'waking' ||
        res.status === 'accepted'
      ) {
        setWorker((prev) => makePendingWorker(prev, 'waking', res.provider));
        showActionToast('Cloud GPU wake requested. Startup takes about 2–4 minutes.', 'ok');
        return;
      }
      if (res.status === 'coalesced') {
        setWorker((prev) => makePendingWorker(prev, 'waking', res.provider));
        showActionToast('Cloud GPU wake is already in progress.', 'ok');
        return;
      }
      if (res.status === 'failed') {
        setWorker((prev) => makePendingWorker(prev, 'wake_failed', res.provider));
        showActionToast('Unable to wake the cloud GPU runtime. Check server logs.', 'error');
        return;
      }
      if (res.status === 'disabled') {
        showActionToast('Serverless GPU auto-wake is disabled on this server.', 'error');
        return;
      }
      showActionToast('Cloud GPU wake request was not triggered.', 'error');
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        showActionToast('GPU control is disabled on the external guest listener. Use the private studio URL.', 'error');
        return;
      }
      setWorker((prev) => makePendingWorker(prev, 'wake_failed'));
      showActionToast('Unable to wake the cloud GPU runtime. Check server logs.', 'error');
    }
  }, [showActionToast, user]);

  const handleRunPaletteAction = useCallback(
    async (actionId: StudioActionId) => {
      const targetTrack = activePaletteTrack;
      switch (actionId) {
        case 'create':
          setActiveView('create');
          return;
        case 'library':
          setActiveView('library');
          return;
        case 'seeds':
          setActiveView('seeds');
          return;
        case 'batch':
          setActiveView('batches');
          return;
        case 'wiki':
        case 'tutorials':
          setActiveView('wiki');
          return;
        case 'cover':
          if (targetTrack) setStudioTrackId(targetTrack.id);
          setActiveView('create');
          return;
        case 'repaint':
        case 'extend':
          if (targetTrack) {
            setStudioTrackId(targetTrack.id);
            setActiveView('studio');
          }
          return;
        case 'tune':
          if (targetTrack) {
            setStudioTrackId(targetTrack.id);
            setVocalTuneFocusSeq((n) => n + 1);
            setActiveView('studio');
          }
          return;
        case 'stems':
          if (!targetTrack) return;
          if (!user?.quota.can_use_stems) {
            showActionToast('Stem splitting is disabled for your account quota.', 'error');
            return;
          }
          try {
            await api.tracks.requestStems(targetTrack.id, false);
            await refreshWorkspaceData(activeWorkspaceId);
            setStudioTrackId(targetTrack.id);
            setActiveView('studio');
            showActionToast(`Queued 4-stem split for "${targetTrack.title}".`, 'ok');
          } catch (err) {
            showActionToast(err instanceof Error ? err.message : 'Failed to queue stem split', 'error');
          }
          return;
        case 'download': {
          if (!targetTrack) return;
          const a = document.createElement('a');
          a.href = api.tracks.audioUrl(targetTrack.id, 'wav');
          a.download = `${targetTrack.title.replace(/[^a-z0-9._-]+/gi, '_')}.wav`;
          a.click();
          return;
        }
        case 'reverse':
          if (!targetTrack) return;
          try {
            const rev = await api.tracks.reverse(targetTrack.id);
            await refreshWorkspaceData(activeWorkspaceId);
            setStudioTrackId(rev.id);
            playTrack(rev, api.tracks.audioUrl(rev.id, 'wav'));
            showActionToast(`Created reversed track "${rev.title}".`, 'ok');
          } catch (err) {
            showActionToast(err instanceof Error ? err.message : 'Failed to reverse track', 'error');
          }
          return;
        case 'midi':
          if (!targetTrack) return;
          try {
            const res = await api.tracks.exportMidi(targetTrack.id);
            const url = URL.createObjectURL(res.blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = res.filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            window.setTimeout(() => URL.revokeObjectURL(url), 5000);
            showActionToast(`Downloaded ${res.filename} (${res.notes} notes via ${res.engine}).`, 'ok');
          } catch (err) {
            showActionToast(err instanceof Error ? err.message : 'Failed to export MIDI', 'error');
          }
          return;
      }
    },
    [activePaletteTrack, activeWorkspaceId, playTrack, refreshWorkspaceData, showActionToast, user],
  );

  if (booting) {
    return (
      <div className="auth-screen">
        <div className="card" style={{ maxWidth: 360, width: '100%', textAlign: 'center' }}>
          <strong>Loading Open Music Studio...</strong>
        </div>
      </div>
    );
  }

  if (!user) {
    return (
      <AuthView
        initialStep={authStep}
        accountEmail={authEmail}
        resolvedTheme={resolvedTheme}
        onChangeTheme={handleChangeTheme}
        onAuthenticated={bootstrapSession}
      />
    );
  }

  return (
    <>
      <audio
        ref={audioRef}
        preload="metadata"
        onTimeUpdate={(e) => setCurrentTimeSec(e.currentTarget.currentTime)}
        onLoadedMetadata={(e) => setDurationSec(e.currentTarget.duration || currentTrack?.duration_sec || 0)}
        onEnded={() => setIsPlaying(false)}
        onPause={() => setIsPlaying(false)}
        onPlay={() => setIsPlaying(true)}
      />

      <AppShell
        user={user}
        activeView={activeView}
        onSelectView={(v) => {
          if (v === 'admin' && user.role !== 'admin') return;
          setActiveView(v);
        }}
        workspaces={workspaces}
        activeWorkspaceId={activeWorkspaceId}
        onSelectWorkspace={setActiveWorkspaceId}
        onCreateWorkspace={handleCreateWorkspace}
        worker={worker}
        onDismissWakeError={() => {
          setWorker((prev) => (prev?.status === 'wake_failed' ? null : prev));
        }}
        sseConnected={sseConnected}
        onWakeGpu={handleWakeGpu}
        onShutdownGpu={handleShutdownGpu}
        themePref={themePref}
        resolvedTheme={resolvedTheme}
        onChangeTheme={handleChangeTheme}
        onLogout={handleLogout}
        onChangePassword={async (currentPassword, newPassword, totpCode) => {
          await api.auth.changePassword(currentPassword, newPassword, totpCode);
        }}
        onStartMfaRotate={async (password, totpCode) => {
          return api.auth.startMfaRotate(password, totpCode);
        }}
        onConfirmMfaRotate={async (newTotpCode) => {
          const res = await api.auth.confirmMfaRotate(newTotpCode);
          return res.recovery_codes || [];
        }}
        onRegenerateRecoveryCodes={async (pw, totp) => {
          const res = await api.auth.regenerateRecoveryCodes(pw, totp);
          return res.recovery_codes;
        }}
        currentTrack={currentTrack}
        isPlaying={isPlaying}
        currentTimeSec={currentTimeSec}
        durationSec={durationSec || currentTrack?.duration_sec || 0}
        volume={volume}
        selectedOutputId={selectedOutputId}
        onTogglePlay={handleTogglePlay}
        onPrevTrack={() => handlePrevNextTrack(-1)}
        onNextTrack={() => handlePrevNextTrack(1)}
        onSeek={handleSeekMaster}
        onVolumeChange={setVolume}
        onSelectOutputDevice={(id) => void handleSelectOutputDevice(id)}
        onToggleStarCurrent={() => {
          if (currentTrack) void handleToggleStar(currentTrack);
        }}
        onOpenCurrentInStudio={() => {
          if (currentTrack) handleOpenInStudio(currentTrack.id);
        }}
        onOpenActionsPalette={() => setPaletteOpen(true)}
      >
        {actionToast && (
          <div
            className={actionToast.tone === 'error' ? 'banner banner-error' : 'banner banner-ok'}
            role={actionToast.tone === 'error' ? 'alert' : 'status'}
            style={{ marginBottom: 12 }}
          >
            {actionToast.message}
          </div>
        )}
        {activeView === 'create' && (
          <CreateView
            user={user}
            workspaceId={activeWorkspaceId}
            tracks={tracks}
            jobs={jobs}
            seeds={seeds}
            activeTrackId={currentTrack?.id || null}
            onPlayTrack={(t) => playTrack(t)}
            onOpenInStudio={handleOpenInStudio}
            onRefreshData={() => refreshWorkspaceData(activeWorkspaceId)}
            onToggleStar={handleToggleStar}
            preselectedSeedId={preselectedSeedId}
            onClearPreselectedSeed={() => setPreselectedSeedId(null)}
          />
        )}

        {activeView === 'studio' && (
          <StudioView
            user={user}
            tracks={tracks}
            initialTrackId={studioTrackId}
            vocalTuneFocusSeq={vocalTuneFocusSeq}
            onConsumeVocalTuneFocus={handleConsumeVocalTuneFocus}
            onSelectTrackId={setStudioTrackId}
            onPlayUrl={(t, url) => playTrack(t, url)}
            currentTimeSec={currentTimeSec}
            onSeekMaster={handleSeekMaster}
            onRefreshData={() => refreshWorkspaceData(activeWorkspaceId)}
            pinnedActionIds={pinnedActionIds}
            onRunPaletteAction={(id) => void handleRunPaletteAction(id)}
            onOpenActionsPalette={() => setPaletteOpen(true)}
          />
        )}

        {activeView === 'library' && (
          <LibraryView
            workspaceId={activeWorkspaceId}
            onPlayTrack={(t) => playTrack(t)}
            onOpenInStudio={handleOpenInStudio}
            onRefreshGlobal={() => refreshWorkspaceData(activeWorkspaceId)}
          />
        )}

        {activeView === 'seeds' && (
          <SeedsVoicesView
            user={user}
            workspaceId={activeWorkspaceId}
            seeds={seeds}
            onRefreshSeeds={() => refreshWorkspaceData(activeWorkspaceId)}
            onUseSeedForCover={handleUseSeedForCover}
          />
        )}

        {activeView === 'batches' && (
          <BatchQueueView
            user={user}
            workspaceId={activeWorkspaceId}
            refreshSignal={batchRefreshSignal}
          />
        )}

        {activeView === 'stats' && <StatsView user={user} />}

        {activeView === 'admin' && user.role === 'admin' && (
          <AdminView currentUserId={user.id} />
        )}

        {activeView === 'wiki' && <WikiView onWatchTutorial={setActiveTutorial} />}
      </AppShell>

      <TutorialPopupPlayer
        tutorial={activeTutorial}
        pauseSignal={tutorialPauseSignal}
        onClose={() => setActiveTutorial(null)}
        onVideoPlay={() => {
          const el = audioRef.current;
          if (el && !el.paused) {
            el.pause();
            setIsPlaying(false);
          }
        }}
      />

      <ActionPalette
        open={paletteOpen}
        activeTrack={activePaletteTrack}
        pinnedIds={pinnedActionIds}
        canUseStems={user.quota.can_use_stems}
        onClose={() => setPaletteOpen(false)}
        onRunAction={(id) => void handleRunPaletteAction(id)}
        onTogglePin={handleTogglePinAction}
      />
    </>
  );
};
