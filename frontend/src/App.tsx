/** Root Open Music Studio application shell, auth/MFA gate, SSE live sync, and persistent audio playback. */

import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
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
import { type AuthStep, AuthView } from './views/AuthView';
import { CreateView } from './views/CreateView';
import { StudioView } from './views/StudioView';
import { LibraryView } from './views/LibraryView';
import { SeedsVoicesView } from './views/SeedsVoicesView';
import { BatchQueueView } from './views/BatchQueueView';
import { StatsView } from './views/StatsView';
import { AdminView } from './views/AdminView';
import { WikiView } from './views/WikiView';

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
  const [preselectedSeedId, setPreselectedSeedId] = useState<string | null>(null);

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

  // Global 401 unauthorized hook
  useEffect(() => {
    setUnauthorizedHandler(() => {
      setUser(null);
      setAuthStep('login');
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  // Fetch workspaces & studio data once MFA-verified
  const refreshWorkspaceData = useCallback(
    async (wsId?: string) => {
      const targetWs = wsId || activeWorkspaceId;
      if (!targetWs) return;
      const [trackList, jobList, seedList, statsRes] = await Promise.all([
        api.tracks.list({ workspace_id: targetWs, limit: 100 }).catch(() => [] as TrackOut[]),
        api.jobs.list({ workspace_id: targetWs, limit: 50 }).catch(() => [] as JobOut[]),
        api.seeds.list().catch(() => [] as AudioSeedOut[]),
        api.stats.me().catch(() => null),
      ]);
      setTracks(trackList);
      setJobs(jobList);
      setSeeds(seedList);
      if (statsRes) {
        const primaryWorker =
          statsRes.workers.find((w) => w.status !== 'offline') || statsRes.workers[0] || null;
        setWorker(primaryWorker);
      }
      setCurrentTrack((prev) => {
        if (!prev) return prev;
        const fresh = trackList.find((t) => t.id === prev.id);
        return fresh || prev;
      });
    },
    [activeWorkspaceId],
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
          setWorker((prev) => ({
            worker_id: prev?.worker_id || `${evt.provider || 'serverless'}-pending`,
            gpu_model: prev?.gpu_model || 'L4',
            status: 'waking',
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
          }));
          return;
        }
        api.stats
          .me()
          .then((s) => {
            const w = s.workers.find((x) => x.status !== 'offline') || s.workers[0] || null;
            setWorker(w);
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
          setWorker(w);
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

  const handleShutdownGpu = useCallback(async () => {
    if (user?.role === 'admin') {
      await api.admin.shutdownWorker(worker?.worker_id);
    } else {
      await api.workerControl.shutdown(worker?.worker_id);
    }
    const s = await api.stats.me().catch(() => null);
    if (s) {
      const w = s.workers.find((x) => x.status !== 'offline') || s.workers[0] || null;
      setWorker(w);
    }
  }, [user, worker]);

  const handleLogout = useCallback(async () => {
    audioRef.current?.pause();
    setIsPlaying(false);
    setCurrentTrack(null);
    await api.auth.logout();
    setUser(null);
    setAuthStep('login');
  }, []);

  const handleOpenInStudio = useCallback((trackId: string) => {
    setStudioTrackId(trackId);
    setActiveView('studio');
  }, []);

  const handleUseSeedForCover = useCallback((seedId: string) => {
    setPreselectedSeedId(seedId);
    setActiveView('create');
  }, []);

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
        sseConnected={sseConnected}
        onShutdownGpu={handleShutdownGpu}
        themePref={themePref}
        resolvedTheme={resolvedTheme}
        onChangeTheme={handleChangeTheme}
        onLogout={handleLogout}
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
      >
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
            onSelectTrackId={setStudioTrackId}
            onPlayUrl={(t, url) => playTrack(t, url)}
            currentTimeSec={currentTimeSec}
            onSeekMaster={handleSeekMaster}
            onRefreshData={() => refreshWorkspaceData(activeWorkspaceId)}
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

        {activeView === 'admin' && user.role === 'admin' && <AdminView />}

        {activeView === 'wiki' && <WikiView />}
      </AppShell>
    </>
  );
};
