/**
 * Create View:
 * - [Simple | Custom] Composer with Title, Lyrics + clickable metatag chips, Style/Exclude, BPM/Key/Duration/Batch/Seed, Cover Seed picker
 * - Debounced Composer Draft Autosave (`PUT /api/workspaces/{id}/draft` + localStorage backup) with Saved/Saving indicator
 * - Live Take Feed (jobs + completed tracks) with Play, Studio, Replace, Extend, Stems, Cover, Download
 * - Collapsible Right Inspector Drawer with Lineage Tree + [Reuse Prompt / Copy Seed]
 */

import React, { useEffect, useRef, useState } from 'react';
import {
  Copy,
  Download,
  GitBranch,
  Layers,
  PanelRightClose,
  PanelRightOpen,
  Play,
  Scissors,
  Sliders,
  Sparkles,
  Star,
  XCircle,
} from 'lucide-react';
import { api } from '../api/client';
import type {
  AudioSeedOut,
  ComposerDraftPayload,
  ComposerMode,
  JobOut,
  TrackDetailOut,
  TrackOut,
  UserProfileOut,
} from '../types/api';
import { extractErrorMessage, formatEngineProvenance, formatTimecode } from '../utils/format';

const METATAGS = ['[Intro]', '[Verse]', '[Chorus]', '[Bridge]', '[Outro]'] as const;

const DEFAULT_DRAFT: ComposerDraftPayload = {
  caption: '',
  lyrics: '',
  style_prompt: '',
  exclude_styles: '',
  instrumental: false,
  bpm: 118,
  duration_sec: 60,
  seed: null,
  batch_size: 1,
  parent_seed_id: null,
  cover_strength: 0.6,
};

export interface CreateViewProps {
  user: UserProfileOut;
  workspaceId: string;
  tracks: TrackOut[];
  jobs: JobOut[];
  seeds: AudioSeedOut[];
  activeTrackId: string | null;
  onPlayTrack: (track: TrackOut) => void;
  onOpenInStudio: (trackId: string, focusSection?: 'repaint' | 'extend' | 'stems') => void;
  onRefreshData: () => Promise<void>;
  onToggleStar: (track: TrackOut) => Promise<void>;
  preselectedSeedId?: string | null;
  onClearPreselectedSeed?: () => void;
}

export const CreateView: React.FC<CreateViewProps> = ({
  user,
  workspaceId,
  tracks,
  jobs,
  seeds,
  activeTrackId,
  onPlayTrack,
  onOpenInStudio,
  onRefreshData,
  onToggleStar,
  preselectedSeedId,
  onClearPreselectedSeed,
}) => {
  const [mode, setMode] = useState<ComposerMode>('simple');
  const [title, setTitle] = useState('');
  const [musicalKey, setMusicalKey] = useState('');
  const [draft, setDraft] = useState<ComposerDraftPayload>(DEFAULT_DRAFT);
  const [draftLoadedWs, setDraftLoadedWs] = useState<string | null>(null);
  const [draftStatus, setDraftStatus] = useState<'idle' | 'saving' | 'saved' | 'error'>('idle');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Right Inspector Drawer
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [selectedTrackId, setSelectedTrackId] = useState<string | null>(null);
  const [selectedDetail, setSelectedDetail] = useState<TrackDetailOut | null>(null);

  const lyricsRef = useRef<HTMLTextAreaElement | null>(null);
  const saveTimerRef = useRef<number | null>(null);
  const skipNextSaveRef = useRef(true);

  const localDraftKey = `oms-draft-${workspaceId}`;

  // Load workspace draft from server (with localStorage reconciliation)
  useEffect(() => {
    if (!workspaceId) return;
    let cancelled = false;
    skipNextSaveRef.current = true;
    setDraftStatus('idle');

    api.workspaces
      .getDraft(workspaceId)
      .then((res) => {
        if (cancelled) return;
        const serverHasContent =
          Boolean(res.updated_at) ||
          Boolean(res.payload?.caption || res.payload?.lyrics || res.payload?.style_prompt);
        let mergedMode: ComposerMode = res.mode === 'custom' ? 'custom' : 'simple';
        let mergedPayload: ComposerDraftPayload = {
          ...DEFAULT_DRAFT,
          ...(res.payload || {}),
        };

        if (!serverHasContent) {
          try {
            const localRaw = window.sessionStorage.getItem(localDraftKey);
            if (localRaw) {
              const parsed = JSON.parse(localRaw) as {
                mode?: ComposerMode;
                payload?: Partial<ComposerDraftPayload>;
              };
              if (parsed.mode === 'custom' || parsed.mode === 'simple') mergedMode = parsed.mode;
              if (parsed.payload) mergedPayload = { ...DEFAULT_DRAFT, ...parsed.payload };
            }
          } catch {
            // Ignore malformed session backup
          }
        }

        setMode(mergedMode);
        setDraft(mergedPayload);
        setDraftLoadedWs(workspaceId);
        if (serverHasContent) setDraftStatus('saved');
      })
      .catch(() => {
        if (!cancelled) {
          setDraftLoadedWs(workspaceId);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [workspaceId, localDraftKey]);

  // Apply preselected Cover seed when navigated from Seeds & Voices (wait until draft hydration finishes)
  useEffect(() => {
    if (!preselectedSeedId || !workspaceId || draftLoadedWs !== workspaceId) return;
    setDraft((prev) => ({ ...prev, parent_seed_id: preselectedSeedId }));
    setNotice('Audio seed attached for Cover generation.');
    onClearPreselectedSeed?.();
  }, [preselectedSeedId, draftLoadedWs, workspaceId, onClearPreselectedSeed]);

  // Debounced autosave to localStorage + PUT /api/workspaces/{id}/draft
  useEffect(() => {
    if (!workspaceId || draftLoadedWs !== workspaceId) return;
    if (skipNextSaveRef.current) {
      skipNextSaveRef.current = false;
      return;
    }

    try {
      window.sessionStorage.setItem(localDraftKey, JSON.stringify({ mode, payload: draft }));
    } catch {
      // Ignore storage quota errors
    }

    setDraftStatus('saving');
    if (saveTimerRef.current !== null) {
      window.clearTimeout(saveTimerRef.current);
    }
    saveTimerRef.current = window.setTimeout(() => {
      api.workspaces
        .putDraft(workspaceId, mode, draft)
        .then(() => setDraftStatus('saved'))
        .catch(() => setDraftStatus('error'));
    }, 650);

    return () => {
      if (saveTimerRef.current !== null) {
        window.clearTimeout(saveTimerRef.current);
      }
    };
  }, [workspaceId, draftLoadedWs, mode, draft, localDraftKey]);

  // Load selected track detail for Right Inspector Drawer
  useEffect(() => {
    const targetId = selectedTrackId || tracks[0]?.id || null;
    if (!targetId) {
      setSelectedDetail(null);
      return;
    }
    let cancelled = false;
    api.tracks
      .get(targetId)
      .then((detail) => {
        if (!cancelled) setSelectedDetail(detail);
      })
      .catch(() => {
        if (!cancelled) setSelectedDetail(null);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedTrackId, tracks]);

  const updateDraft = <K extends keyof ComposerDraftPayload>(key: K, value: ComposerDraftPayload[K]) => {
    setDraft((prev) => ({ ...prev, [key]: value }));
  };

  const insertMetatag = (tag: string) => {
    const el = lyricsRef.current;
    const current = draft.lyrics || '';
    if (!el) {
      updateDraft('lyrics', `${current}${current && !current.endsWith('\n') ? '\n' : ''}${tag}\n`);
      return;
    }
    const start = el.selectionStart ?? current.length;
    const end = el.selectionEnd ?? current.length;
    const prefix = current.slice(0, start);
    const suffix = current.slice(end);
    const insertText = `${prefix && !prefix.endsWith('\n') ? '\n' : ''}${tag}\n`;
    const next = `${prefix}${insertText}${suffix}`;
    updateDraft('lyrics', next);
    window.requestAnimationFrame(() => {
      const pos = prefix.length + insertText.length;
      el.focus();
      el.setSelectionRange(pos, pos);
    });
  };

  const handleGenerate = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    setSubmitting(true);
    try {
      const isCover = Boolean(draft.parent_seed_id);
      const effectiveStyle = [
        mode === 'custom' ? draft.style_prompt.trim() : '',
        musicalKey.trim() ? `Key: ${musicalKey.trim()}` : '',
      ]
        .filter(Boolean)
        .join(', ');

      const res = await api.jobs.generate({
        workspace_id: workspaceId,
        job_type: isCover ? 'cover' : 'text2music',
        mode,
        title: title.trim() || null,
        caption: mode === 'simple' ? draft.caption : '',
        lyrics: mode === 'simple' ? '' : draft.lyrics,
        style_prompt: effectiveStyle,
        exclude_styles: mode === 'simple' ? '' : draft.exclude_styles,
        instrumental: draft.instrumental,
        bpm: draft.bpm,
        duration: draft.duration_sec,
        seed: draft.seed,
        batch_size: draft.batch_size,
        parent_seed_id: draft.parent_seed_id,
        cover_strength: draft.cover_strength ?? 0.6,
      });
      setNotice(`Enqueued ${res.job_ids.length} ${isCover ? 'cover' : 'generation'} job(s).`);
      await onRefreshData();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to submit generation job'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleCancelJob = async (jobId: string) => {
    setError(null);
    try {
      await api.jobs.cancel(jobId);
      await onRefreshData();
    } catch (err) {
      setError(extractErrorMessage(err, 'Unable to cancel job'));
    }
  };

  const handleDismissJob = async (jobId: string) => {
    setError(null);
    try {
      await api.jobs.dismiss(jobId);
      await onRefreshData();
    } catch (err) {
      setError(extractErrorMessage(err, 'Unable to dismiss failed job'));
    }
  };

  const handleClearFailedJobs = async () => {
    setError(null);
    try {
      await api.jobs.dismissFailed(workspaceId);
      await onRefreshData();
    } catch (err) {
      setError(extractErrorMessage(err, 'Unable to clear failed jobs'));
    }
  };

  const handleRequestStems = async (trackId: string) => {
    setError(null);
    try {
      await api.tracks.requestStems(trackId, false);
      setNotice('4-stem Demucs separation enqueued.');
      await onRefreshData();
    } catch (err) {
      setError(extractErrorMessage(err, 'Unable to request stems'));
    }
  };

  const handleReusePrompt = (detail: TrackDetailOut) => {
    setMode(detail.lyrics ? 'custom' : 'simple');
    setTitle(detail.title);
    setDraft((prev) => ({
      ...prev,
      caption: detail.style_prompt || detail.title,
      lyrics: detail.lyrics || '',
      style_prompt: detail.style_prompt || '',
      exclude_styles: detail.exclude_style || '',
      bpm: detail.bpm ?? prev.bpm,
      seed: detail.seed_value ?? null,
    }));
    setNotice(`Loaded prompt and seed from "${detail.title}" into Composer.`);
  };

  const activeJobs = jobs.filter((j) => j.status === 'queued' || j.status === 'claimed' || j.status === 'running' || j.status === 'failed');
  const hasFailedJobs = activeJobs.some((j) => j.status === 'failed');

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Create</h1>
          <p className="page-subtitle">
            Compose tracks with ACE-Step 1.5, attach Cover audio seeds, and stream live takes.
          </p>
        </div>

        <button
          type="button"
          className="btn btn-sm"
          onClick={() => setInspectorOpen((prev) => !prev)}
        >
          {inspectorOpen ? <PanelRightClose size={15} /> : <PanelRightOpen size={15} />}
          <span>{inspectorOpen ? 'Hide Inspector' : 'Show Inspector'}</span>
        </button>
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}
      {notice && <div className="banner banner-ok">{notice}</div>}

      <div className={`create-layout${inspectorOpen ? '' : ' inspector-collapsed'}`}>
        {/* LEFT: COMPOSER FORM */}
        <form className="card" onSubmit={(e) => void handleGenerate(e)}>
          <div className="card-header">
            <div className="segmented" role="tablist" aria-label="Composer mode">
              <button
                type="button"
                role="tab"
                aria-selected={mode === 'simple'}
                className={`segmented-btn${mode === 'simple' ? ' is-active' : ''}`}
                onClick={() => setMode('simple')}
              >
                Simple
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === 'custom'}
                className={`segmented-btn${mode === 'custom' ? ' is-active' : ''}`}
                onClick={() => setMode('custom')}
              >
                Custom
              </button>
            </div>

            <span
              className={`badge${draftStatus === 'saved' ? ' badge-ok' : draftStatus === 'saving' ? ' badge-warn' : ''}`}
              data-testid="draft-save-indicator"
            >
              {draftStatus === 'saving'
                ? 'Saving...'
                : draftStatus === 'saved'
                  ? 'Draft Saved'
                  : draftStatus === 'error'
                    ? 'Save Failed'
                    : 'Draft Ready'}
            </span>
          </div>

          <label htmlFor="composer-title" className="field">
            <span className="field-label">Track Title (optional)</span>
            <input
              id="composer-title"
              type="text"
              className="input"
              maxLength={160}
              placeholder="Midnight Analog Sketch"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </label>

          {mode === 'simple' ? (
            <label htmlFor="composer-caption" className="field">
              <span className="field-label">Song Description</span>
              <textarea
                id="composer-caption"
                className="textarea"
                placeholder="Warm analog synthwave ballad with intimate baritone vocals, tape saturation, and crisp 118 BPM drum machine groove..."
                value={draft.caption}
                onChange={(e) => updateDraft('caption', e.target.value)}
              />
            </label>
          ) : (
            <>
              <div className="field">
                <label htmlFor="composer-lyrics" className="field-label">
                  Lyrics
                  <span style={{ fontWeight: 400 }}>Click tags to insert at cursor</span>
                </label>
                <div className="chip-row" aria-label="Lyric section tags">
                  {METATAGS.map((tag) => (
                    <button
                      key={tag}
                      type="button"
                      className="chip mono"
                      onClick={() => insertMetatag(tag)}
                    >
                      {tag}
                    </button>
                  ))}
                </div>
                <textarea
                  id="composer-lyrics"
                  ref={lyricsRef}
                  className="textarea"
                  style={{ minHeight: 132 }}
                  placeholder={'[Verse]\nCity rain on warm concrete...\n\n[Chorus]\nHold the signal through the static...'}
                  value={draft.lyrics}
                  onChange={(e) => updateDraft('lyrics', e.target.value)}
                />
              </div>

              <label htmlFor="composer-style" className="field">
                <span className="field-label">Style of Music</span>
                <input
                  id="composer-style"
                  type="text"
                  className="input"
                  placeholder="indie electronic, warm analog bass, clean acoustic guitar, studio tape"
                  value={draft.style_prompt}
                  onChange={(e) => updateDraft('style_prompt', e.target.value)}
                />
              </label>

              <label htmlFor="composer-exclude" className="field">
                <span className="field-label">Exclude Styles</span>
                <input
                  id="composer-exclude"
                  type="text"
                  className="input"
                  placeholder="heavy distortion, screaming, harsh clipping"
                  value={draft.exclude_styles}
                  onChange={(e) => updateDraft('exclude_styles', e.target.value)}
                />
              </label>
            </>
          )}

          <label
            htmlFor="composer-instrumental"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, cursor: 'pointer' }}
          >
            <input
              id="composer-instrumental"
              type="checkbox"
              checked={draft.instrumental}
              onChange={(e) => updateDraft('instrumental', e.target.checked)}
            />
            <span>Instrumental (no vocals)</span>
          </label>

          <div className="grid-2" style={{ gap: 10 }}>
            <label htmlFor="composer-bpm" className="field">
              <span className="field-label">BPM (40–240)</span>
              <input
                id="composer-bpm"
                type="number"
                className="input mono"
                min={40}
                max={240}
                value={draft.bpm ?? ''}
                onChange={(e) => updateDraft('bpm', e.target.value ? Number(e.target.value) : null)}
              />
            </label>

            <label htmlFor="composer-key" className="field">
              <span className="field-label">Key (optional)</span>
              <input
                id="composer-key"
                type="text"
                className="input"
                placeholder="A minor"
                value={musicalKey}
                onChange={(e) => setMusicalKey(e.target.value)}
              />
            </label>

            <label htmlFor="composer-duration" className="field">
              <span className="field-label">Duration (10–300s)</span>
              <input
                id="composer-duration"
                type="number"
                className="input mono"
                min={10}
                max={300}
                value={draft.duration_sec}
                onChange={(e) => updateDraft('duration_sec', Number(e.target.value) || 60)}
              />
            </label>

            <label htmlFor="composer-batch" className="field">
              <span className="field-label">Batch (1–{Math.min(4, user.quota.max_batch_size)})</span>
              <select
                id="composer-batch"
                className="select mono"
                value={draft.batch_size}
                onChange={(e) => updateDraft('batch_size', Number(e.target.value))}
              >
                {[1, 2, 3, 4]
                  .filter((n) => n <= user.quota.max_batch_size)
                  .map((n) => (
                    <option key={n} value={n}>
                      {n} {n === 1 ? 'take' : 'takes'}
                    </option>
                  ))}
              </select>
            </label>
          </div>

          <div className="grid-2" style={{ gap: 10 }}>
            <label htmlFor="composer-seed" className="field">
              <span className="field-label">Seed (optional)</span>
              <input
                id="composer-seed"
                type="number"
                className="input mono"
                placeholder="Random"
                min={0}
                value={draft.seed ?? ''}
                onChange={(e) => updateDraft('seed', e.target.value ? Number(e.target.value) : null)}
              />
            </label>

            <label htmlFor="composer-cover-seed" className="field">
              <span className="field-label">Cover Reference Seed</span>
              <select
                id="composer-cover-seed"
                className="select"
                disabled={!user.quota.can_use_covers}
                value={draft.parent_seed_id || ''}
                onChange={(e) => updateDraft('parent_seed_id', e.target.value || null)}
              >
                <option value="">None (Text to Music)</option>
                {seeds.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.title} ({formatTimecode(s.duration_sec)})
                  </option>
                ))}
              </select>
            </label>
          </div>

          {draft.parent_seed_id && (
            <label htmlFor="composer-cover-strength" className="field">
              <span className="field-label">
                Cover Adherence Strength <span className="mono">{Math.round((draft.cover_strength ?? 0.6) * 100)}%</span>
              </span>
              <input
                id="composer-cover-strength"
                type="number"
                className="input mono"
                min={0}
                max={1}
                step={0.05}
                value={draft.cover_strength ?? 0.6}
                onChange={(e) => updateDraft('cover_strength', Number(e.target.value))}
              />
            </label>
          )}

          <button type="submit" className="btn btn-primary" disabled={submitting}>
            <Sparkles size={15} />
            <span>
              {submitting
                ? 'Enqueuing...'
                : draft.parent_seed_id
                  ? `Generate Cover (${draft.batch_size})`
                  : `Generate Track (${draft.batch_size})`}
            </span>
          </button>
        </form>

        {/* CENTER: LIVE TAKE FEED */}
        <section className="card" aria-label="Live take feed">
          <div className="card-header">
            <h2 className="card-title">Live Take Feed</h2>
            <span className="badge">{tracks.length} tracks</span>
          </div>

          {activeJobs.length > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--fg-muted)', textTransform: 'uppercase' }}>
                  Active &amp; Recent Jobs
                </div>
                {hasFailedJobs && (
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    aria-label="Clear Failed jobs in this workspace"
                    onClick={() => void handleClearFailedJobs()}
                  >
                    <XCircle size={14} aria-hidden="true" />
                    <span>Clear Failed</span>
                  </button>
                )}
              </div>
              {activeJobs.slice(0, 6).map((job) => {
                const jobTitle =
                  typeof job.payload_json?.title === 'string' && job.payload_json.title
                    ? job.payload_json.title
                    : `${job.job_type} job`;
                const statusBadge =
                  job.status === 'running' || job.status === 'claimed'
                    ? 'badge badge-slate'
                    : job.status === 'failed'
                      ? 'badge badge-danger'
                      : 'badge badge-warn';

                return (
                  <div key={job.id} className="take-card">
                    <div className="take-row">
                      <div>
                        <strong style={{ fontSize: 13.5 }}>{jobTitle}</strong>
                        <div className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>
                          {job.job_type} · {job.engine_id} · attempt {job.attempt_count}/{job.max_attempts}
                        </div>
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                        <span className={statusBadge}>{job.status}</span>
                        {job.status === 'queued' && (
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            aria-label={`Cancel queued job ${jobTitle}`}
                            onClick={() => void handleCancelJob(job.id)}
                          >
                            <XCircle size={14} aria-hidden="true" />
                            <span>Cancel</span>
                          </button>
                        )}
                        {job.status === 'failed' && (
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            aria-label={`Dismiss failed job ${jobTitle}`}
                            onClick={() => void handleDismissJob(job.id)}
                          >
                            <XCircle size={14} aria-hidden="true" />
                            <span>Dismiss</span>
                          </button>
                        )}
                      </div>
                    </div>
                    {job.error_message && (
                      <div style={{ fontSize: 12, color: 'var(--danger)' }}>{job.error_message}</div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {tracks.length === 0 ? (
            <div className="banner">
              No completed takes in this workspace yet. Compose a prompt on the left to generate your first track.
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              {tracks.map((track) => {
                const isSelected = (selectedTrackId || tracks[0]?.id) === track.id;
                const isCurrent = activeTrackId === track.id;
                return (
                  <article
                    key={track.id}
                    className={`take-card${isSelected ? ' is-selected' : ''}`}
                    onClick={() => setSelectedTrackId(track.id)}
                  >
                    <div className="take-row">
                      <div style={{ minWidth: 0 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
                          <strong style={{ fontSize: 14 }}>{track.title}</strong>
                          <span className="badge">{track.operation}</span>
                          <span className="badge badge-slate" data-testid="ai-provenance-badge">
                            {formatEngineProvenance(track.engine_id)}
                          </span>
                          {isCurrent && <span className="badge badge-accent">Playing</span>}
                        </div>
                        <div className="mono" style={{ fontSize: 11.5, color: 'var(--fg-muted)', marginTop: 2 }}>
                          {formatTimecode(track.duration_sec)}
                          {track.bpm ? ` · ${track.bpm} BPM` : ''}
                          {track.seed_value != null ? ` · seed ${track.seed_value}` : ''}
                        </div>
                      </div>

                      <button
                        type="button"
                        className="btn btn-icon btn-ghost"
                        aria-label={track.is_starred ? 'Unstar track' : 'Star track'}
                        onClick={(e) => {
                          e.stopPropagation();
                          void onToggleStar(track);
                        }}
                      >
                        <Star
                          size={15}
                          fill={track.is_starred ? 'var(--accent)' : 'none'}
                          color={track.is_starred ? 'var(--accent)' : 'currentColor'}
                        />
                      </button>
                    </div>

                    {track.style_prompt && (
                      <div style={{ fontSize: 12.5, color: 'var(--fg-muted)' }}>{track.style_prompt}</div>
                    )}

                    <div className="chip-row" onClick={(e) => e.stopPropagation()}>
                      <button type="button" className="btn btn-sm btn-primary" onClick={() => onPlayTrack(track)}>
                        <Play size={13} />
                        <span>Play</span>
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-slate"
                        onClick={() => onOpenInStudio(track.id)}
                      >
                        <Sliders size={13} />
                        <span>Studio</span>
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => onOpenInStudio(track.id, 'repaint')}
                      >
                        <Scissors size={13} />
                        <span>Replace</span>
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => onOpenInStudio(track.id, 'extend')}
                      >
                        <span>Extend</span>
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={!user.quota.can_use_stems}
                        onClick={() => void handleRequestStems(track.id)}
                      >
                        <Layers size={13} />
                        <span>Stems</span>
                      </button>
                      <a
                        className="btn btn-sm"
                        href={api.tracks.audioUrl(track.id, 'wav')}
                        download
                      >
                        <Download size={13} />
                        <span>WAV</span>
                      </a>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>

        {/* RIGHT: COLLAPSIBLE INSPECTOR DRAWER */}
        {inspectorOpen && (
          <aside className="card" aria-label="Track inspector drawer">
            <div className="card-header">
              <h2 className="card-title">Inspector</h2>
              {selectedDetail && (
                <button
                  type="button"
                  className="btn btn-sm btn-tint-accent"
                  onClick={() => handleReusePrompt(selectedDetail)}
                >
                  <Copy size={13} />
                  <span>Reuse Prompt</span>
                </button>
              )}
            </div>

            {!selectedDetail ? (
              <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>
                Select a take to inspect lyrics, prompt tags, seed, and version lineage.
              </div>
            ) : (
              <>
                <div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
                    <strong style={{ fontSize: 14.5 }}>{selectedDetail.title}</strong>
                    <span className="badge badge-slate">
                      {formatEngineProvenance(selectedDetail.engine_id)}
                    </span>
                  </div>
                  <div className="mono" style={{ fontSize: 11.5, color: 'var(--fg-muted)', marginTop: 2 }}>
                    {formatTimecode(selectedDetail.duration_sec)}
                    {selectedDetail.seed_value != null ? ` · Seed ${selectedDetail.seed_value}` : ''}
                  </div>
                </div>

                {selectedDetail.style_prompt && (
                  <div className="field">
                    <span className="field-label">Style Prompt</span>
                    <div style={{ fontSize: 12.5 }}>{selectedDetail.style_prompt}</div>
                  </div>
                )}

                {selectedDetail.lyrics && (
                  <div className="field">
                    <span className="field-label">Lyrics</span>
                    <pre
                      style={{
                        margin: 0,
                        whiteSpace: 'pre-wrap',
                        fontFamily: 'var(--font-body)',
                        fontSize: 12.5,
                        background: 'var(--sidebar-bg)',
                        padding: 10,
                        borderRadius: 9,
                        border: '1px solid var(--border)',
                        maxHeight: 200,
                        overflowY: 'auto',
                      }}
                    >
                      {selectedDetail.lyrics}
                    </pre>
                  </div>
                )}

                <div className="field">
                  <span className="field-label">
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
                      <GitBranch size={13} /> Lineage ({selectedDetail.lineage.length})
                    </span>
                  </span>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {selectedDetail.lineage.map((node) => (
                      <button
                        key={node.id}
                        type="button"
                        className={`btn btn-sm${node.id === selectedDetail.id ? ' btn-slate' : ''}`}
                        style={{ justifyContent: 'space-between', width: '100%' }}
                        onClick={() => setSelectedTrackId(node.id)}
                      >
                        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{node.title}</span>
                        <span className="mono" style={{ fontSize: 10.5 }}>
                          {node.operation}
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              </>
            )}
          </aside>
        )}
      </div>
    </div>
  );
};
