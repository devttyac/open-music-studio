/**
 * Dedicated Studio View:
 * - Interactive 256-bin WaveformCanvas with Replace Section [start_sec - end_sec] brackets
 * - Repaint submission + A/B Audition toggle (Original vs Candidate) + Commit / Discard Candidate
 * - Extend Track controls
 * - On-Demand 4-Stem Demucs separation + Synchronized Web Audio Mixer (M/S/faders, Save Mix State, Export ZIP, Client-Side Bounce Master WAV)
 */

import React, { useEffect, useRef, useState } from 'react';
import {
  Check,
  Command,
  Download,
  FileMusic,
  Layers,
  Pause,
  Play,
  RotateCcw,
  Save,
  Scissors,
  Sliders,
  Trash2,
  Wand2,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import {
  STUDIO_ACTIONS,
  type StudioActionId,
  getActionIcon,
} from '../components/ActionPalette';
import {
  STEM_NAMES,
  StemMixerEngine,
  defaultStemMixState,
  getOrUnlockAudioContext,
} from '../audio/engine';
import type {
  PeaksPayload,
  StemMixState,
  StemName,
  TrackDetailOut,
  TrackOut,
  UserProfileOut,
  VocalTuneKey,
  VocalTuneScale,
} from '../types/api';
import { extractErrorMessage, formatEngineProvenance, formatTimecode } from '../utils/format';
import { WaveformCanvas, clampSelectionBounds } from '../components/WaveformCanvas';
import { Slider } from '../components/Slider';

export interface StudioViewProps {
  user: UserProfileOut;
  tracks: TrackOut[];
  initialTrackId: string | null;
  vocalTuneFocusSeq?: number;
  onConsumeVocalTuneFocus?: () => void;
  onSelectTrackId: (id: string) => void;
  onPlayUrl: (track: TrackOut, overrideUrl?: string) => void;
  currentTimeSec: number;
  onSeekMaster: (sec: number) => void;
  onRefreshData: () => Promise<void>;
  pinnedActionIds?: StudioActionId[];
  onRunPaletteAction?: (actionId: StudioActionId) => void;
  onOpenActionsPalette?: () => void;
}

const STEM_LABELS: Record<StemName, string> = {
  vocals: 'Vocals',
  drums: 'Drums',
  bass: 'Bass',
  other: 'Other',
};

const VOCAL_TUNE_KEYS: readonly VocalTuneKey[] = [
  'Auto',
  'C',
  'C#',
  'D',
  'D#',
  'E',
  'F',
  'F#',
  'G',
  'G#',
  'A',
  'A#',
  'B',
];

const VOCAL_TUNE_SCALES: readonly VocalTuneScale[] = [
  'Major',
  'Minor',
  'Chromatic',
  'Pentatonic Major',
  'Pentatonic Minor',
  'Dorian',
  'Mixolydian',
];

export const StudioView: React.FC<StudioViewProps> = ({
  user,
  tracks,
  initialTrackId,
  vocalTuneFocusSeq = 0,
  onConsumeVocalTuneFocus,
  onSelectTrackId,
  onPlayUrl,
  currentTimeSec,
  onSeekMaster,
  onRefreshData,
  pinnedActionIds = ['reverse', 'midi'],
  onRunPaletteAction,
  onOpenActionsPalette,
}) => {
  const activeId = initialTrackId || tracks[0]?.id || null;

  const [detail, setDetail] = useState<TrackDetailOut | null>(null);
  const [peaks, setPeaks] = useState<[number, number][]>([]);
  const [candidates, setCandidates] = useState<TrackOut[]>([]);
  const [auditionMode, setAuditionMode] = useState<'original' | 'candidate'>('original');

  // Replace Section form
  const [selStart, setSelStart] = useState(0);
  const [selEnd, setSelEnd] = useState(4);
  const [repaintLyrics, setRepaintLyrics] = useState('');
  const [repaintStyle, setRepaintStyle] = useState('');

  // Extend form
  const [extendFromSec, setExtendFromSec] = useState(0);
  const [extendDuration, setExtendDuration] = useState(30);
  const [extendLyrics, setExtendLyrics] = useState('');
  const [extendStyle, setExtendStyle] = useState('');

  // Vocal Tune form
  const vocalTuneSectionRef = useRef<HTMLElement | null>(null);
  const vocalTuneKeySelectRef = useRef<HTMLSelectElement | null>(null);
  const lastHandledFocusSeqRef = useRef(0);
  const [vtKey, setVtKey] = useState<VocalTuneKey>('Auto');
  const [vtScale, setVtScale] = useState<VocalTuneScale>('Major');
  const [vtRetuneSpeed, setVtRetuneSpeed] = useState(0.25);
  const [vtCorrectionStrength, setVtCorrectionStrength] = useState(0.85);
  const [vtTranspose, setVtTranspose] = useState(0);
  const [vtPreserveFormants, setVtPreserveFormants] = useState(true);
  const [vtAllowFullTrack, setVtAllowFullTrack] = useState(false);
  const [stemsRequiredError, setStemsRequiredError] = useState(false);

  // 4-Stem Web Audio Mixer
  const mixerRef = useRef<StemMixerEngine | null>(null);
  const [mixState, setMixState] = useState<StemMixState>(defaultStemMixState());
  const [mixerLoaded, setMixerLoaded] = useState(false);
  const [mixerLoading, setMixerLoading] = useState(false);
  const [mixerPlaying, setMixerPlaying] = useState(false);
  const [mixerTimeSec, setMixerTimeSec] = useState(0);
  const [bouncing, setBouncing] = useState(false);
  const [savingMix, setSavingMix] = useState(false);

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  if (!mixerRef.current) {
    mixerRef.current = new StemMixerEngine();
  }

  // Stop stem mixer cleanly on unmount or track change
  useEffect(() => {
    return () => {
      mixerRef.current?.stop();
    };
  }, []);

  // Poll stem mixer playhead when active
  useEffect(() => {
    if (!mixerPlaying) return;
    const id = window.setInterval(() => {
      const m = mixerRef.current;
      if (!m) return;
      const t = m.getCurrentTime();
      setMixerTimeSec(t);
      if (t >= m.getDuration() - 0.05 && m.getDuration() > 0) {
        m.stop();
        setMixerPlaying(false);
        setMixerTimeSec(0);
      }
    }, 100);
    return () => window.clearInterval(id);
  }, [mixerPlaying]);

  const loadTrackWorkbench = async (trackId: string) => {
    setError(null);
    setVtAllowFullTrack(false);
    setStemsRequiredError(false);
    mixerRef.current?.stop();
    setMixerLoaded(false);
    setMixerPlaying(false);
    setMixerTimeSec(0);

    try {
      const [trackDetail, peaksData, allWithCandidates] = await Promise.all([
        api.tracks.get(trackId),
        api.tracks.peaks(trackId).catch((): PeaksPayload => ({
          version: 1,
          bins: 0,
          sample_rate: 48000,
          channels: 2,
          duration_sec: 0,
          peaks: [],
        })),
        api.tracks.list({ include_candidates: true, limit: 200 }),
      ]);

      setDetail(trackDetail);
      setPeaks(peaksData.peaks || []);

      const dur = Math.max(2, trackDetail.duration_sec || peaksData.duration_sec || 10);
      const initialSel = clampSelectionBounds(
        Math.min(1, dur * 0.15),
        Math.min(dur, Math.max(3, dur * 0.55)),
        dur,
      );
      setSelStart(initialSel.startSec);
      setSelEnd(initialSel.endSec);
      setRepaintLyrics(trackDetail.lyrics || '');
      setRepaintStyle(trackDetail.style_prompt || '');
      setExtendFromSec(Number(dur.toFixed(1)));
      setExtendStyle(trackDetail.style_prompt || '');

      // Restore saved mix state verbatim (FR-11)
      const saved = trackDetail.stem_mix_state_json;
      if (saved) {
        const base = defaultStemMixState();
        for (const name of STEM_NAMES) {
          if (saved[name]) {
            base[name] = {
              volume: saved[name]!.volume ?? 1.0,
              muted: Boolean(saved[name]!.muted),
              solo: Boolean(saved[name]!.solo),
            };
          }
        }
        setMixState(base);
        mixerRef.current?.setMixState(base);
      } else {
        const fresh = defaultStemMixState();
        setMixState(fresh);
        mixerRef.current?.setMixState(fresh);
      }

      const childCandidates = allWithCandidates.filter(
        (t) => t.parent_track_id === trackDetail.id && t.status === 'candidate',
      );
      setCandidates(childCandidates);
      setAuditionMode('original');
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to load track in Studio'));
    }
  };

  useEffect(() => {
    if (activeId) {
      void loadTrackWorkbench(activeId);
    } else {
      setDetail(null);
    }
  }, [activeId]);

  const focusVocalTunePanel = () => {
    if (typeof vocalTuneSectionRef.current?.scrollIntoView === 'function') {
      vocalTuneSectionRef.current.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    vocalTuneKeySelectRef.current?.focus();
  };

  useEffect(() => {
    if (vocalTuneFocusSeq === 0) {
      lastHandledFocusSeqRef.current = 0;
      return;
    }
    if (detail && vocalTuneFocusSeq > 0 && vocalTuneFocusSeq !== lastHandledFocusSeqRef.current) {
      lastHandledFocusSeqRef.current = vocalTuneFocusSeq;
      focusVocalTunePanel();
      onConsumeVocalTuneFocus?.();
    }
  }, [vocalTuneFocusSeq, detail, onConsumeVocalTuneFocus]);

  const activeCandidate = candidates[0] || null;
  const hasAllFourStems = Boolean(
    detail && STEM_NAMES.every((name) => detail.stems.some((s) => s.stem_name === name)),
  );

  const handleRepaintSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!detail) return;
    setError(null);
    setNotice(null);
    setBusyAction('repaint');
    try {
      await api.tracks.repaint(detail.id, {
        start_sec: selStart,
        end_sec: selEnd,
        lyrics: repaintLyrics,
        style_prompt: repaintStyle,
      });
      setNotice(`Repaint job enqueued for [${formatTimecode(selStart)} – ${formatTimecode(selEnd)}].`);
      await onRefreshData();
      await loadTrackWorkbench(detail.id);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to submit Repaint job'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleAuditionToggle = (target: 'original' | 'candidate') => {
    if (!detail) return;
    setAuditionMode(target);
    if (target === 'candidate' && activeCandidate) {
      onPlayUrl(activeCandidate, api.tracks.audioUrl(activeCandidate.id, 'wav'));
    } else {
      onPlayUrl(detail, api.tracks.audioUrl(detail.id, 'wav'));
    }
  };

  const handleCommitCandidate = async () => {
    if (!activeCandidate || !detail) return;
    setError(null);
    setBusyAction('commit');
    try {
      const committed = await api.tracks.commitCandidate(activeCandidate.id);
      setNotice(`Committed "${committed.title}" as a new ready version.`);
      await onRefreshData();
      onSelectTrackId(committed.id);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to commit candidate'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleDiscardCandidate = async () => {
    if (!activeCandidate || !detail) return;
    setError(null);
    setBusyAction('discard');
    try {
      await api.tracks.discardCandidate(activeCandidate.id);
      setNotice(
        activeCandidate.operation === 'vocal_tune'
          ? 'Vocal Tune candidate discarded; original track unchanged.'
          : 'Candidate repaint discarded; original track unchanged.',
      );
      await onRefreshData();
      await loadTrackWorkbench(detail.id);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to discard candidate'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleVocalTuneSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!detail) return;
    setError(null);
    setNotice(null);
    setStemsRequiredError(false);
    setBusyAction('vocal_tune');
    try {
      const tuned = await api.tracks.vocalTune(detail.id, {
        key: vtKey,
        scale: vtScale,
        retune_speed: vtRetuneSpeed,
        correction_strength: vtCorrectionStrength,
        transpose_semitones: vtTranspose,
        preserve_formants: vtPreserveFormants,
        allow_full_track: !hasAllFourStems ? vtAllowFullTrack : false,
        create_candidate: true,
      });
      const detectedInfo =
        vtKey === 'Auto' && tuned.detected_key ? ` (detected ${tuned.detected_key})` : '';
      setNotice(
        `Vocal Tune candidate ready: ${tuned.applied_key} ${tuned.scale}${detectedInfo} · ${tuned.processing_ms} ms ($0 GPU). Audition A/B above to Commit or Discard.`,
      );
      await onRefreshData();
      await loadTrackWorkbench(detail.id);
    } catch (err) {
      if (
        err instanceof ApiError &&
        (err.code === 'STEMS_REQUIRED' ||
          (err.status === 409 && err.message.toLowerCase().includes('stem')))
      ) {
        setStemsRequiredError(true);
        setError(
          '4-stem separation is required before vocal tuning a full mix (STEMS_REQUIRED). Click Separate 4 Stems below or enable Direct Full-Track Tuning for solo vocals/acapella.',
        );
      } else {
        setError(extractErrorMessage(err, 'Failed to run Vocal Tune'));
      }
    } finally {
      setBusyAction(null);
    }
  };

  const handleExtendSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!detail) return;
    setError(null);
    setNotice(null);
    setBusyAction('extend');
    try {
      await api.tracks.extend(detail.id, {
        extend_from_sec: extendFromSec,
        duration: extendDuration,
        lyrics: extendLyrics,
        style_prompt: extendStyle,
      });
      setNotice(`Extend job (+${extendDuration}s from ${formatTimecode(extendFromSec)}) enqueued.`);
      await onRefreshData();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to submit Extend job'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleSeparateStems = async (force = false) => {
    if (!detail) return;
    setError(null);
    setNotice(null);
    setBusyAction('stems');
    try {
      await api.tracks.requestStems(detail.id, force);
      setNotice('Demucs 4-stem separation job enqueued.');
      await onRefreshData();
      await loadTrackWorkbench(detail.id);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to enqueue stem separation'));
    } finally {
      setBusyAction(null);
    }
  };

  const ensureMixerLoaded = async (): Promise<boolean> => {
    if (!detail || !hasAllFourStems) return false;
    if (mixerLoaded && mixerRef.current?.isLoaded()) return true;
    setMixerLoading(true);
    setError(null);
    try {
      getOrUnlockAudioContext();
      await mixerRef.current!.loadStems({
        vocals: api.tracks.stemAudioUrl(detail.id, 'vocals'),
        drums: api.tracks.stemAudioUrl(detail.id, 'drums'),
        bass: api.tracks.stemAudioUrl(detail.id, 'bass'),
        other: api.tracks.stemAudioUrl(detail.id, 'other'),
      });
      mixerRef.current!.setMixState(mixState);
      setMixerLoaded(true);
      return true;
    } catch (err) {
      setError(extractErrorMessage(err, 'Unable to decode 4 stems in Web Audio mixer'));
      return false;
    } finally {
      setMixerLoading(false);
    }
  };

  const handleToggleStemPlay = async () => {
    const ok = await ensureMixerLoaded();
    if (!ok || !mixerRef.current) return;
    if (mixerPlaying) {
      const pos = mixerRef.current.pause();
      setMixerTimeSec(pos);
      setMixerPlaying(false);
    } else {
      mixerRef.current.play(mixerTimeSec);
      setMixerPlaying(true);
    }
  };

  const updateStemChannel = (stem: StemName, patch: Partial<StemMixState[StemName]>) => {
    setMixState((prev) => {
      const next: StemMixState = {
        ...prev,
        [stem]: { ...prev[stem], ...patch },
      };
      mixerRef.current?.setMixState(next);
      return next;
    });
  };

  const handleSaveMixState = async () => {
    if (!detail) return;
    setSavingMix(true);
    setError(null);
    try {
      await api.tracks.putMixState(detail.id, mixState);
      setNotice('Stem mix state saved.');
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to save stem mix state'));
    } finally {
      setSavingMix(false);
    }
  };

  const handleBounceMasterWav = async () => {
    if (!detail) return;
    setBouncing(true);
    setError(null);
    try {
      const ok = await ensureMixerLoaded();
      if (!ok || !mixerRef.current) return;
      const wavBlob = await mixerRef.current.bounceMasterWav();
      const url = URL.createObjectURL(wavBlob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${detail.title.replace(/[^a-z0-9._-]+/gi, '_')}-mix-bounce.wav`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 5000);
      setNotice('Bounced 16-bit PCM Master WAV downloaded.');
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to bounce master WAV'));
    } finally {
      setBouncing(false);
    }
  };

  const handleReverseActiveTrack = async () => {
    if (!detail) return;
    setBusyAction('reverse');
    setError(null);
    setNotice(null);
    try {
      const reversed = await api.tracks.reverse(detail.id);
      await onRefreshData();
      onSelectTrackId(reversed.id);
      onPlayUrl(reversed, api.tracks.audioUrl(reversed.id, 'wav'));
      setNotice(`Reversed track created: "${reversed.title}" ($0 GPU).`);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to reverse track'));
    } finally {
      setBusyAction(null);
    }
  };

  const handleExportMidi = async () => {
    if (!detail) return;
    setBusyAction('midi');
    setError(null);
    setNotice(null);
    try {
      const res = await api.tracks.exportMidi(detail.id);
      const url = URL.createObjectURL(res.blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = res.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 5000);
      setNotice(`Exported MIDI (${res.notes} notes via ${res.engine}).`);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to export MIDI'));
    } finally {
      setBusyAction(null);
    }
  };

  if (!tracks.length) {
    return (
      <div className="card">
        <h1 className="page-title">Studio Workbench</h1>
        <p className="page-subtitle">
          Generate or import a track in Create first to unlock Waveform Editing, Repaint A/B Audition, Extend, and the 4-Stem Mixer.
        </p>
      </div>
    );
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Studio</h1>
          <p className="page-subtitle">
            Waveform editor, Replace Section A/B audition, Extend, and synchronized 4-stem Web Audio mixer.
          </p>
        </div>

        <label className="field" style={{ minWidth: 240 }}>
          <span className="field-label">Active Track</span>
          <select
            className="select"
            aria-label="Select track for Studio"
            value={activeId || ''}
            onChange={(e) => onSelectTrackId(e.target.value)}
          >
            {tracks.map((t) => (
              <option key={t.id} value={t.id}>
                {t.title} ({formatTimecode(t.duration_sec)})
              </option>
            ))}
          </select>
        </label>
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}
      {notice && <div className="banner banner-ok">{notice}</div>}

      {detail && (
        <>
          {/* QUICK ACTIONS & PINNED SHORTCUTS */}
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 8,
            }}
            data-testid="studio-quick-actions"
          >
            {pinnedActionIds.map((id) => {
              const meta = STUDIO_ACTIONS.find((a) => a.id === id);
              if (!meta) return null;
              const isBusy = busyAction === id;
              if (id === 'reverse') {
                return (
                  <button
                    key={id}
                    type="button"
                    className="btn btn-sm"
                    disabled={busyAction !== null}
                    onClick={() => void handleReverseActiveTrack()}
                  >
                    <RotateCcw size={13} />
                    <span>{isBusy ? 'Reversing…' : 'Reverse Audio'}</span>
                  </button>
                );
              }
              if (id === 'midi') {
                return (
                  <button
                    key={id}
                    type="button"
                    className="btn btn-sm"
                    disabled={busyAction !== null}
                    onClick={() => void handleExportMidi()}
                  >
                    <FileMusic size={13} />
                    <span>{isBusy ? 'Exporting MIDI…' : 'Export MIDI (.mid)'}</span>
                  </button>
                );
              }
              if (id === 'tune') {
                return (
                  <button
                    key={id}
                    type="button"
                    className="btn btn-sm"
                    disabled={busyAction !== null}
                    onClick={focusVocalTunePanel}
                  >
                    <Sliders size={13} />
                    <span>Vocal Tune</span>
                  </button>
                );
              }
              if (!onRunPaletteAction) return null;
              return (
                <button
                  key={id}
                  type="button"
                  className="btn btn-sm"
                  disabled={busyAction !== null || (id === 'stems' && !user.quota.can_use_stems)}
                  onClick={() => onRunPaletteAction(id)}
                >
                  {getActionIcon(id)}
                  <span>{meta.label}</span>
                </button>
              );
            })}
            {onOpenActionsPalette && (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={onOpenActionsPalette}
              >
                <Command size={13} />
                <span>More Actions (/)</span>
              </button>
            )}
          </div>

          {/* WAVEFORM DECK + REPLACE SECTION */}
          <section className="card">
            <div className="card-header">
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <h2 className="card-title">{detail.title}</h2>
                  <span className="badge badge-slate" data-testid="ai-provenance-badge">
                    {formatEngineProvenance(detail.engine_id)}
                  </span>
                </div>
                <div className="mono" style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                  {detail.operation} · {formatTimecode(detail.duration_sec)}
                  {detail.bpm ? ` · ${detail.bpm} BPM` : ''}
                </div>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={() => onPlayUrl(detail, api.tracks.audioUrl(detail.id, 'wav'))}
              >
                <Play size={14} />
                <span>Audition Master</span>
              </button>
            </div>

            <WaveformCanvas
              peaks={peaks}
              durationSec={detail.duration_sec || 10}
              currentTimeSec={currentTimeSec}
              selectionStartSec={selStart}
              selectionEndSec={selEnd}
              onSeek={onSeekMaster}
              onSelectionChange={(s, e) => {
                setSelStart(s);
                setSelEnd(e);
              }}
            />

            {/* A/B AUDITION BANNER WHEN A CANDIDATE EXISTS */}
            {activeCandidate && (
              <div className="banner banner-ok" data-testid="candidate-ab-bar">
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                  <strong>
                    {activeCandidate.operation === 'vocal_tune'
                      ? 'Vocal Tune Candidate Ready:'
                      : 'Repaint Candidate Ready:'}
                  </strong>
                  {activeCandidate.operation === 'vocal_tune' &&
                    activeCandidate.edit_region_json?.applied_key && (
                      <span className="badge badge-slate">
                        {activeCandidate.edit_region_json.applied_key}
                        {activeCandidate.edit_region_json.scale
                          ? ` ${activeCandidate.edit_region_json.scale}`
                          : ''}
                      </span>
                    )}
                  <div className="segmented" role="group" aria-label="A/B audition toggle">
                    <button
                      type="button"
                      className={`segmented-btn${auditionMode === 'original' ? ' is-active' : ''}`}
                      onClick={() => handleAuditionToggle('original')}
                    >
                      A · Original
                    </button>
                    <button
                      type="button"
                      className={`segmented-btn${auditionMode === 'candidate' ? ' is-active' : ''}`}
                      onClick={() => handleAuditionToggle('candidate')}
                    >
                      B · Candidate
                    </button>
                  </div>
                </div>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={busyAction !== null}
                    onClick={() => void handleCommitCandidate()}
                  >
                    <Check size={14} />
                    <span>Commit Candidate</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-danger"
                    disabled={busyAction !== null}
                    onClick={() => void handleDiscardCandidate()}
                  >
                    <Trash2 size={14} />
                    <span>Discard Candidate</span>
                  </button>
                </div>
              </div>
            )}

            <div className="grid-2">
              {/* REPLACE SECTION FORM */}
              <form
                onSubmit={(e) => void handleRepaintSubmit(e)}
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 10,
                  padding: 14,
                  border: '1px solid var(--border)',
                  borderRadius: 12,
                }}
              >
                <div className="take-row">
                  <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <Scissors size={15} color="var(--accent)" /> Replace Section
                  </strong>
                  <span className="mono" style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>
                    [{formatTimecode(selStart)} – {formatTimecode(selEnd)}]
                  </span>
                </div>

                <label className="field">
                  <span className="field-label">Section Style / Prompt</span>
                  <input
                    type="text"
                    className="input"
                    value={repaintStyle}
                    onChange={(e) => setRepaintStyle(e.target.value)}
                    placeholder="Punchier acoustic guitar solo with warm room reverb"
                  />
                </label>

                <label className="field">
                  <span className="field-label">Section Lyrics</span>
                  <textarea
                    className="textarea"
                    style={{ minHeight: 74 }}
                    value={repaintLyrics}
                    onChange={(e) => setRepaintLyrics(e.target.value)}
                  />
                </label>

                <button type="submit" className="btn btn-primary" disabled={busyAction !== null}>
                  <Scissors size={14} />
                  <span>{busyAction === 'repaint' ? 'Submitting...' : 'Submit Replace Section'}</span>
                </button>
              </form>

              {/* EXTEND TRACK FORM */}
              <form
                onSubmit={(e) => void handleExtendSubmit(e)}
                style={{
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 10,
                  padding: 14,
                  border: '1px solid var(--border)',
                  borderRadius: 12,
                }}
              >
                <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                  <Wand2 size={15} color="var(--accent-2)" /> Extend Track
                </strong>

                <div className="grid-2" style={{ gap: 8 }}>
                  <label className="field">
                    <span className="field-label">Extend From (sec)</span>
                    <input
                      type="number"
                      className="input mono"
                      min={0}
                      max={Math.max(1, detail.duration_sec)}
                      step={0.5}
                      value={extendFromSec}
                      onChange={(e) => setExtendFromSec(Number(e.target.value))}
                    />
                  </label>

                  <label className="field">
                    <span className="field-label">Add Duration (10–300s)</span>
                    <input
                      type="number"
                      className="input mono"
                      min={10}
                      max={300}
                      value={extendDuration}
                      onChange={(e) => setExtendDuration(Number(e.target.value))}
                    />
                  </label>
                </div>

                <label className="field">
                  <span className="field-label">Continuation Style</span>
                  <input
                    type="text"
                    className="input"
                    value={extendStyle}
                    onChange={(e) => setExtendStyle(e.target.value)}
                  />
                </label>

                <label className="field">
                  <span className="field-label">Continuation Lyrics</span>
                  <textarea
                    className="textarea"
                    style={{ minHeight: 62 }}
                    value={extendLyrics}
                    onChange={(e) => setExtendLyrics(e.target.value)}
                    placeholder="[Outro] Fade out with warm Rhodes chords..."
                  />
                </label>

                <button type="submit" className="btn btn-slate" disabled={busyAction !== null}>
                  <Wand2 size={14} />
                  <span>{busyAction === 'extend' ? 'Submitting...' : 'Extend Track'}</span>
                </button>
              </form>
            </div>
          </section>

          {/* VOCAL TUNE ($0 GPU) */}
          <section
            ref={vocalTuneSectionRef}
            className="card"
            data-testid="studio-vocal-tune-panel"
            aria-label="Vocal Tune"
          >
            <div className="card-header">
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <h2 className="card-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <Sliders size={16} color="var(--accent)" />
                    <span>Vocal Tune ($0 GPU)</span>
                  </h2>
                  <span className={`badge${hasAllFourStems ? ' badge-accent' : ' badge-slate'}`}>
                    {hasAllFourStems ? 'Vocals Stem + 4-Stem Remix' : 'No Stems Yet'}
                  </span>
                </div>
                <p className="page-subtitle" style={{ margin: 0 }}>
                  {hasAllFourStems
                    ? 'Tunes only the isolated vocals stem and cleanly remixes it with drums, bass, and other.'
                    : 'Split 4 stems first for full-mix remixing, or enable Direct Full-Track Tuning for solo vocals / acapella.'}
                </p>
              </div>
            </div>

            {stemsRequiredError && !hasAllFourStems && (
              <div className="banner banner-warn" role="status">
                <span>
                  Full-mix tracks require 4-stem separation before Vocal Tune so drums, bass, and instruments stay untouched. Separate 4 stems below or check <strong>Direct Full-Track Tuning</strong> for solo vocals.
                </span>
              </div>
            )}

            <form
              onSubmit={(e) => void handleVocalTuneSubmit(e)}
              style={{ display: 'flex', flexDirection: 'column', gap: 14 }}
            >
              <div className="grid-2" style={{ gap: 12 }}>
                <label className="field">
                  <span className="field-label">Key</span>
                  <select
                    ref={vocalTuneKeySelectRef}
                    className="select"
                    aria-label="Vocal Tune Key"
                    value={vtKey}
                    onChange={(e) => setVtKey(e.target.value as VocalTuneKey)}
                  >
                    {VOCAL_TUNE_KEYS.map((k) => (
                      <option key={k} value={k}>
                        {k}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="field">
                  <span className="field-label">Scale</span>
                  <select
                    className="select"
                    aria-label="Vocal Tune Scale"
                    value={vtScale}
                    onChange={(e) => setVtScale(e.target.value as VocalTuneScale)}
                  >
                    {VOCAL_TUNE_SCALES.map((s) => (
                      <option key={s} value={s}>
                        {s}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <div className="grid-3" style={{ gap: 14 }}>
                <label className="field">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span className="field-label">Retune Speed</span>
                    <span className="mono" style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                      {vtRetuneSpeed <= 0.05
                        ? 'Hard'
                        : vtRetuneSpeed >= 0.85
                          ? 'Natural'
                          : `${Math.round(vtRetuneSpeed * 100)}%`}
                    </span>
                  </div>
                  <Slider
                    value={vtRetuneSpeed}
                    min={0}
                    max={1}
                    step={0.05}
                    ariaLabel="Retune Speed"
                    onChange={setVtRetuneSpeed}
                  />
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      fontSize: 11,
                      color: 'var(--fg-muted)',
                    }}
                  >
                    <span>Hard</span>
                    <span>Natural</span>
                  </div>
                </label>

                <label className="field">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span className="field-label">Correction Strength</span>
                    <span className="mono" style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                      {Math.round(vtCorrectionStrength * 100)}%
                    </span>
                  </div>
                  <Slider
                    value={vtCorrectionStrength}
                    min={0}
                    max={1}
                    step={0.05}
                    ariaLabel="Correction Strength"
                    onChange={setVtCorrectionStrength}
                  />
                </label>

                <label className="field">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span className="field-label">Transpose</span>
                    <span className="mono" style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                      {vtTranspose > 0 ? `+${vtTranspose} st` : `${vtTranspose} st`}
                    </span>
                  </div>
                  <Slider
                    value={vtTranspose}
                    min={-12}
                    max={12}
                    step={1}
                    tone="slate"
                    ariaLabel="Transpose Semitones"
                    onChange={setVtTranspose}
                  />
                </label>
              </div>

              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 18, alignItems: 'center' }}>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13.5, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    aria-label="Preserve Formants"
                    checked={vtPreserveFormants}
                    onChange={(e) => setVtPreserveFormants(e.target.checked)}
                  />
                  <span>Preserve Formants (natural vocal timbre)</span>
                </label>

                {!hasAllFourStems && (
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13.5, cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      aria-label="Direct Full-Track Tuning"
                      checked={vtAllowFullTrack}
                      onChange={(e) => setVtAllowFullTrack(e.target.checked)}
                    />
                    <span>Direct Full-Track Tuning (Solo Vocal / Acapella)</span>
                  </label>
                )}
              </div>

              <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center' }}>
                <button
                  type="submit"
                  className="btn btn-primary"
                  data-testid="studio-vocal-tune-submit"
                  disabled={busyAction !== null}
                >
                  <Sliders size={14} />
                  <span>{busyAction === 'vocal_tune' ? 'Tuning Vocals…' : 'Run Vocal Tune'}</span>
                </button>
              </div>
            </form>
          </section>

          {/* 4-STEM DEMUCS MIXER */}
          <section className="card" aria-label="4-stem mixer">
            <div className="card-header">
              <div>
                <h2 className="card-title">4-Stem Demucs Mixer</h2>
                <p className="page-subtitle" style={{ margin: 0 }}>
                  Synchronized Web Audio playback for Vocals, Drums, Bass, and Other stems with client-side WAV bounce.
                </p>
              </div>

              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={!user.quota.can_use_stems || busyAction !== null}
                  onClick={() => void handleSeparateStems(hasAllFourStems)}
                >
                  <Layers size={14} />
                  <span>{hasAllFourStems ? 'Re-split 4 Stems' : 'Separate 4 Stems'}</span>
                </button>

                {hasAllFourStems && (
                  <>
                    <button
                      type="button"
                      className="btn btn-sm btn-slate"
                      disabled={mixerLoading}
                      onClick={() => void handleToggleStemPlay()}
                    >
                      {mixerPlaying ? <Pause size={14} /> : <Play size={14} />}
                      <span>
                        {mixerLoading
                          ? 'Loading Stems...'
                          : mixerPlaying
                            ? `Pause Mix (${formatTimecode(mixerTimeSec)})`
                            : 'Play 4-Stem Mix'}
                      </span>
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      disabled={savingMix}
                      onClick={() => void handleSaveMixState()}
                    >
                      <Save size={14} />
                      <span>{savingMix ? 'Saving...' : 'Save Mix State'}</span>
                    </button>
                    <a className="btn btn-sm" href={api.tracks.stemsZipUrl(detail.id)} download>
                      <Download size={14} />
                      <span>Export Stems ZIP</span>
                    </a>
                    <button
                      type="button"
                      className="btn btn-sm btn-tint-accent"
                      disabled={bouncing}
                      onClick={() => void handleBounceMasterWav()}
                    >
                      <Download size={14} />
                      <span>{bouncing ? 'Bouncing...' : 'Bounce Master WAV'}</span>
                    </button>
                  </>
                )}
              </div>
            </div>

            {!hasAllFourStems ? (
              <div className="banner">
                Stems have not been separated for this track yet. Click <strong>Separate 4 Stems</strong> to run Demucs (htdemucs) on the GPU worker.
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {STEM_NAMES.map((stem) => {
                  const ch = mixState[stem];
                  return (
                    <div key={stem} className="stem-lane" data-testid={`stem-lane-${stem}`}>
                      <strong style={{ fontSize: 13.5 }}>{STEM_LABELS[stem]}</strong>

                      <div style={{ display: 'flex', gap: 6 }}>
                        <button
                          type="button"
                          className={`stem-toggle${ch.muted ? ' is-muted' : ''}`}
                          aria-label={`Mute ${STEM_LABELS[stem]}`}
                          aria-pressed={ch.muted}
                          onClick={() => updateStemChannel(stem, { muted: !ch.muted })}
                        >
                          M
                        </button>
                        <button
                          type="button"
                          className={`stem-toggle${ch.solo ? ' is-solo' : ''}`}
                          aria-label={`Solo ${STEM_LABELS[stem]}`}
                          aria-pressed={ch.solo}
                          onClick={() => updateStemChannel(stem, { solo: !ch.solo })}
                        >
                          S
                        </button>
                      </div>

                      <Slider
                        value={ch.volume}
                        min={0}
                        max={1.5}
                        step={0.01}
                        tone={stem === 'vocals' ? 'accent' : 'slate'}
                        ariaLabel={`${STEM_LABELS[stem]} gain`}
                        onChange={(v) => updateStemChannel(stem, { volume: v })}
                      />

                      <span className="mono" style={{ fontSize: 12, textAlign: 'right' }}>
                        {Math.round(ch.volume * 100)}%
                      </span>

                      <a
                        className="btn btn-sm btn-ghost"
                        href={api.tracks.stemAudioUrl(detail.id, stem)}
                        download
                      >
                        <Download size={13} />
                        <span>WAV</span>
                      </a>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
};
