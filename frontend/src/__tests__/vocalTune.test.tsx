import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, api, setCsrfToken } from '../api/client';
import type {
  AudioSeedOut,
  TrackDetailOut,
  TrackOut,
  UserProfileOut,
  VocalTuneSeedOut,
  VocalTuneTrackOut,
} from '../types/api';
import { formatEngineProvenance } from '../utils/format';
import { SeedsVoicesView } from '../views/SeedsVoicesView';
import { StudioView } from '../views/StudioView';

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

function makeTrack(overrides: Partial<TrackOut> = {}): TrackOut {
  return {
    id: 'track-1',
    owner_user_id: 'u-1',
    workspace_id: 'ws-1',
    job_id: 'job-1',
    parent_track_id: null,
    parent_seed_id: null,
    operation: 'text2music',
    status: 'ready',
    title: 'Lead Vocal Take',
    lyrics: 'Hello world',
    style_prompt: 'indie pop',
    exclude_style: null,
    bpm: 120,
    duration_sec: 16,
    seed_value: 42,
    engine_id: 'ace-step-1.5',
    edit_region_json: null,
    size_bytes: 4096,
    is_starred: false,
    stem_mix_state_json: null,
    notes: null,
    created_at: '2026-12-27T00:00:00Z',
    updated_at: '2026-12-27T00:00:00Z',
    ...overrides,
  };
}

function makeDetail(track: TrackOut, withStems = false): TrackDetailOut {
  const stems = withStems
    ? (['vocals', 'drums', 'bass', 'other'] as const).map((stem_name, idx) => ({
        id: `stem-${idx}`,
        track_id: track.id,
        stem_name,
        size_bytes: 1024,
        last_accessed_at: '2026-12-27T00:00:00Z',
        created_at: '2026-12-27T00:00:00Z',
      }))
    : [];
  return {
    ...track,
    stems,
    lineage: [
      {
        id: track.id,
        title: track.title,
        operation: track.operation,
        status: track.status,
        parent_track_id: track.parent_track_id,
        parent_seed_id: track.parent_seed_id,
        created_at: track.created_at,
      },
    ],
  };
}

const sampleSeed: AudioSeedOut = {
  id: 'seed-1',
  owner_user_id: 'u-1',
  workspace_id: 'ws-1',
  title: 'Dry Vocal Hook',
  source_type: 'upload',
  original_mime: 'audio/wav',
  duration_sec: 4.5,
  size_bytes: 8192,
  sha256: 'abc123',
  created_at: '2026-12-27T00:00:00Z',
};

describe('Vocal Tune formatting, API client & UI flows', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    setCsrfToken('csrf-vt-token');
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
    setCsrfToken(null);
  });

  it('formats oms-dsp-vocal-tune engine provenance badge', () => {
    expect(formatEngineProvenance('oms-dsp-vocal-tune')).toBe('DSP · Vocal Tune');
    expect(formatEngineProvenance('oms-dsp-reverse')).toBe('DSP · Reverse Audio');
    expect(formatEngineProvenance('ace-step-1.5')).toBe('AI · ACE-Step 1.5');
  });

  it('sends CSRF-authenticated POST requests for api.tracks.vocalTune and api.seeds.vocalTune', async () => {
    const trackOut: VocalTuneTrackOut = {
      ...makeTrack({
        id: 'track-vt-1',
        parent_track_id: 'track-1',
        operation: 'vocal_tune',
        status: 'candidate',
        title: 'Lead Vocal Take (Tuned)',
        engine_id: 'oms-dsp-vocal-tune',
      }),
      detected_key: 'C',
      applied_key: 'C',
      scale: 'Major',
      source_mode: 'full_track',
      processing_ms: 145,
    };
    const seedOut: VocalTuneSeedOut = {
      ...sampleSeed,
      id: 'seed-vt-1',
      title: 'Dry Vocal Hook (Tuned)',
      source_type: 'vocal_tune',
      parent_seed_id: 'seed-1',
      detected_key: 'A',
      applied_key: 'A',
      scale: 'Minor',
      processing_ms: 92,
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: { code: 'STEMS_REQUIRED', message: '4-stem separation is required' },
          }),
          { status: 409, headers: { 'content-type': 'application/json' } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify(trackOut), {
          status: 201,
          headers: { 'content-type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify(seedOut), {
          status: 201,
          headers: { 'content-type': 'application/json' },
        }),
      );

    globalThis.fetch = fetchMock as unknown as typeof fetch;

    await expect(
      api.tracks.vocalTune('track-1', {
        key: 'Auto',
        scale: 'Major',
        retune_speed: 0.25,
        correction_strength: 0.85,
        transpose_semitones: 0,
        preserve_formants: true,
      }),
    ).rejects.toMatchObject({ status: 409, code: 'STEMS_REQUIRED' });

    const tunedTrack = await api.tracks.vocalTune('track-1', {
      key: 'C',
      scale: 'Major',
      retune_speed: 0,
      correction_strength: 1,
      transpose_semitones: -12,
      preserve_formants: false,
      allow_full_track: true,
      create_candidate: true,
    });
    expect(tunedTrack.source_mode).toBe('full_track');
    expect(fetchMock.mock.calls[1][0]).toBe('/api/tracks/track-1/vocal-tune');
    expect((fetchMock.mock.calls[1][1] as RequestInit).headers).toMatchObject({
      'x-csrf-token': 'csrf-vt-token',
    });

    const tunedSeed = await api.seeds.vocalTune('seed-1', {
      key: 'Auto',
      scale: 'Minor',
      retune_speed: 0.5,
      correction_strength: 0.9,
      transpose_semitones: 2,
      preserve_formants: true,
      title: 'Tuned Hook',
    });
    expect(tunedSeed.parent_seed_id).toBe('seed-1');
    expect(fetchMock.mock.calls[2][0]).toBe('/api/seeds/seed-1/vocal-tune');
  });

  it('handles 409 STEMS_REQUIRED, allow_full_track reset on track switch, and A/B Commit/Discard in StudioView', async () => {
    const track1 = makeTrack({ id: 'track-1', title: 'Full Mix Track' });
    const track2 = makeTrack({ id: 'track-2', title: 'Second Track' });
    const candidate: TrackOut = makeTrack({
      id: 'track-cand-1',
      parent_track_id: 'track-1',
      operation: 'vocal_tune',
      status: 'candidate',
      title: 'Full Mix Track (Tuned)',
      engine_id: 'oms-dsp-vocal-tune',
      edit_region_json: {
        applied_key: 'G',
        detected_key: 'G',
        scale: 'Dorian',
      },
    });

    let currentCandidates: TrackOut[] = [];

    vi.spyOn(api.tracks, 'get').mockImplementation(async (id) =>
      makeDetail(id === 'track-2' ? track2 : track1, false),
    );
    vi.spyOn(api.tracks, 'peaks').mockResolvedValue({
      version: 1,
      bins: 2,
      sample_rate: 48000,
      channels: 2,
      duration_sec: 16,
      peaks: [
        [-0.5, 0.5],
        [-0.4, 0.4],
      ],
    });
    vi.spyOn(api.tracks, 'list').mockImplementation(async () => [
      track1,
      track2,
      ...currentCandidates,
    ]);

    const vocalTuneSpy = vi
      .spyOn(api.tracks, 'vocalTune')
      .mockRejectedValueOnce(new ApiError(409, '4-stem separation required', 'STEMS_REQUIRED'))
      .mockImplementationOnce(async (_id, body) => {
        currentCandidates = [candidate];
        return {
          ...candidate,
          detected_key: 'G',
          applied_key: body.key === 'Auto' ? 'G' : body.key,
          scale: body.scale,
          source_mode: 'full_track',
          processing_ms: 88,
        };
      });
    const commitSpy = vi.spyOn(api.tracks, 'commitCandidate').mockResolvedValue({
      ...candidate,
      status: 'ready',
    });
    const discardSpy = vi.spyOn(api.tracks, 'discardCandidate').mockImplementation(async () => {
      currentCandidates = [];
      return { ...candidate, status: 'discarded' };
    });

    const onSelectTrackId = vi.fn();
    const onPlayUrl = vi.fn();
    const onRefreshData = vi.fn(async () => undefined);

    const { rerender } = render(
      <StudioView
        user={baseUser}
        tracks={[track1, track2]}
        initialTrackId="track-1"
        onSelectTrackId={onSelectTrackId}
        onPlayUrl={onPlayUrl}
        currentTimeSec={0}
        onSeekMaster={vi.fn()}
        onRefreshData={onRefreshData}
      />,
    );

    const panel = await screen.findByTestId('studio-vocal-tune-panel');
    expect(panel.textContent).toContain('No Stems Yet');

    const keySelect = screen.getByLabelText('Vocal Tune Key') as HTMLSelectElement;
    const scaleSelect = screen.getByLabelText('Vocal Tune Scale') as HTMLSelectElement;
    expect(Array.from(keySelect.options).map((o) => o.value)).toEqual([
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
    ]);
    expect(Array.from(scaleSelect.options).map((o) => o.value)).toEqual([
      'Major',
      'Minor',
      'Chromatic',
      'Pentatonic Major',
      'Pentatonic Minor',
      'Dorian',
      'Mixolydian',
    ]);

    const formantsCheckbox = screen.getByLabelText('Preserve Formants') as HTMLInputElement;
    expect(formantsCheckbox.checked).toBe(true);

    // First submit triggers 409 STEMS_REQUIRED guidance
    fireEvent.click(screen.getByTestId('studio-vocal-tune-submit'));
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('STEMS_REQUIRED');
    });
    expect(screen.getByRole('status').textContent).toContain('Direct Full-Track Tuning');

    // Enable Direct Full-Track Tuning, select Dorian + -12 st, and submit
    const fullTrackCheckbox = screen.getByLabelText('Direct Full-Track Tuning') as HTMLInputElement;
    fireEvent.click(fullTrackCheckbox);
    expect(fullTrackCheckbox.checked).toBe(true);
    fireEvent.change(scaleSelect, { target: { value: 'Dorian' } });
    fireEvent.change(screen.getByLabelText('Transpose Semitones'), { target: { value: '-12' } });
    fireEvent.click(screen.getByTestId('studio-vocal-tune-submit'));

    await waitFor(() => {
      expect(screen.getByTestId('candidate-ab-bar')).toBeTruthy();
    });
    expect(vocalTuneSpy).toHaveBeenLastCalledWith(
      'track-1',
      expect.objectContaining({
        scale: 'Dorian',
        transpose_semitones: -12,
        preserve_formants: true,
        allow_full_track: true,
        create_candidate: true,
      }),
    );

    const abBar = screen.getByTestId('candidate-ab-bar');
    expect(abBar.textContent).toContain('Vocal Tune Candidate Ready:');
    expect(abBar.textContent).toContain('G Dorian');

    fireEvent.click(screen.getByRole('button', { name: 'B · Candidate' }));
    expect(onPlayUrl).toHaveBeenCalledWith(
      candidate,
      '/api/tracks/track-cand-1/audio?format=wav',
    );

    fireEvent.click(screen.getByRole('button', { name: 'Discard Candidate' }));
    await waitFor(() => {
      expect(discardSpy).toHaveBeenCalledWith('track-cand-1');
    });
    await waitFor(() => {
      expect(screen.queryByTestId('candidate-ab-bar')).toBeNull();
    });

    // Restore candidate to verify Commit Candidate & allowFullTrack reset on track switch
    currentCandidates = [candidate];
    rerender(
      <StudioView
        user={baseUser}
        tracks={[track1, track2]}
        initialTrackId="track-2"
        onSelectTrackId={onSelectTrackId}
        onPlayUrl={onPlayUrl}
        currentTimeSec={0}
        onSeekMaster={vi.fn()}
        onRefreshData={onRefreshData}
      />,
    );
    await waitFor(() => {
      expect((screen.getByLabelText('Direct Full-Track Tuning') as HTMLInputElement).checked).toBe(
        false,
      );
    });

    // Switch back to track-1 and commit candidate
    rerender(
      <StudioView
        user={baseUser}
        tracks={[track1, track2]}
        initialTrackId="track-1"
        onSelectTrackId={onSelectTrackId}
        onPlayUrl={onPlayUrl}
        currentTimeSec={0}
        onSeekMaster={vi.fn()}
        onRefreshData={onRefreshData}
      />,
    );
    await waitFor(() => {
      expect(screen.getByTestId('candidate-ab-bar')).toBeTruthy();
    });
    fireEvent.click(screen.getByRole('button', { name: 'Commit Candidate' }));
    await waitFor(() => {
      expect(commitSpy).toHaveBeenCalledWith('track-cand-1');
      expect(onSelectTrackId).toHaveBeenCalledWith('track-cand-1');
    });
  });

  it('shows Vocals Stem + 4-Stem Remix badge when 4 stems exist', async () => {
    const track1 = makeTrack({ id: 'track-stems' });
    vi.spyOn(api.tracks, 'get').mockResolvedValue(makeDetail(track1, true));
    vi.spyOn(api.tracks, 'peaks').mockResolvedValue({
      version: 1,
      bins: 1,
      sample_rate: 48000,
      channels: 2,
      duration_sec: 16,
      peaks: [[-0.2, 0.2]],
    });
    vi.spyOn(api.tracks, 'list').mockResolvedValue([track1]);

    render(
      <StudioView
        user={baseUser}
        tracks={[track1]}
        initialTrackId="track-stems"
        onSelectTrackId={vi.fn()}
        onPlayUrl={vi.fn()}
        currentTimeSec={0}
        onSeekMaster={vi.fn()}
        onRefreshData={vi.fn(async () => undefined)}
      />,
    );

    const panel = await screen.findByTestId('studio-vocal-tune-panel');
    expect(panel.textContent).toContain('Vocals Stem + 4-Stem Remix');
    expect(screen.queryByLabelText('Direct Full-Track Tuning')).toBeNull();
  });

  it('submits inline Vocal Tune in SeedsVoicesView, opens Preview, and respects can_use_covers', async () => {
    const tunedSeed: VocalTuneSeedOut = {
      ...sampleSeed,
      id: 'seed-tuned-99',
      title: 'Dry Vocal Hook (Tuned)',
      source_type: 'vocal_tune',
      parent_seed_id: 'seed-1',
      detected_key: 'A',
      applied_key: 'A',
      scale: 'Minor',
      processing_ms: 110,
    };

    const seedTuneSpy = vi.spyOn(api.seeds, 'vocalTune').mockResolvedValue(tunedSeed);
    const onRefreshSeeds = vi.fn(async () => undefined);
    const onUseSeedForCover = vi.fn();

    const { rerender } = render(
      <SeedsVoicesView
        user={baseUser}
        workspaceId="ws-1"
        seeds={[sampleSeed]}
        onRefreshSeeds={onRefreshSeeds}
        onUseSeedForCover={onUseSeedForCover}
      />,
    );

    fireEvent.click(screen.getByLabelText('Vocal Tune Dry Vocal Hook'));
    const inlinePanel = screen.getByTestId('seed-vocal-tune-panel-seed-1');
    expect(inlinePanel).toBeTruthy();

    fireEvent.change(screen.getByLabelText('Seed Vocal Tune Scale'), {
      target: { value: 'Minor' },
    });
    fireEvent.change(screen.getByLabelText('Tuned Seed Title'), {
      target: { value: 'Dry Vocal Hook (Tuned)' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Create Tuned Seed' }));

    await waitFor(() => {
      expect(seedTuneSpy).toHaveBeenCalledWith(
        'seed-1',
        expect.objectContaining({
          key: 'Auto',
          scale: 'Minor',
          preserve_formants: true,
          title: 'Dry Vocal Hook (Tuned)',
        }),
      );
      expect(onRefreshSeeds).toHaveBeenCalledTimes(1);
    });

    // Re-render with refreshed seeds list containing tunedSeed; preview should already be open
    rerender(
      <SeedsVoicesView
        user={baseUser}
        workspaceId="ws-1"
        seeds={[tunedSeed, sampleSeed]}
        onRefreshSeeds={onRefreshSeeds}
        onUseSeedForCover={onUseSeedForCover}
      />,
    );

    expect(screen.getByText(/Created tuned seed "Dry Vocal Hook \(Tuned\)" in A Minor/i)).toBeTruthy();
    const audioEl = document.querySelector('audio');
    expect(audioEl?.getAttribute('src')).toBe('/api/seeds/seed-tuned-99/audio');

    const coverBtns = screen.getAllByRole('button', { name: 'Use as Cover Seed' });
    fireEvent.click(coverBtns[0]);
    expect(onUseSeedForCover).toHaveBeenCalledWith('seed-tuned-99');

    // Disabled when can_use_covers is false
    rerender(
      <SeedsVoicesView
        user={{ ...baseUser, quota: { ...baseUser.quota, can_use_covers: false } }}
        workspaceId="ws-1"
        seeds={[sampleSeed]}
        onRefreshSeeds={onRefreshSeeds}
        onUseSeedForCover={onUseSeedForCover}
      />,
    );
    expect(
      (screen.getByLabelText('Vocal Tune Dry Vocal Hook') as HTMLButtonElement).disabled,
    ).toBe(true);
  });
});
