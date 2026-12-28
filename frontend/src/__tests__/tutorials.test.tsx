import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { WikiView } from '../views/WikiView';
import { TutorialPopupPlayer } from '../components/TutorialPopupPlayer';
import { ActionPalette } from '../components/ActionPalette';
import { api } from '../api/client';
import type { TutorialItemOut } from '../types/api';

const sampleTutorial: TutorialItemOut = {
  slug: 'oms-first-track-create',
  title: 'Create Your First Track',
  duration_sec: 95,
  width: 1280,
  height: 720,
  fps: 30,
  chapters: [
    { scene_id: 'open-create', title: 'Open Create', start_sec: 0, end_sec: 30 },
    { scene_id: 'write-prompt', title: 'Write Prompt', start_sec: 30, end_sec: 95 },
  ],
  synthetic_media_disclosure: true,
  subject_types: ['synthetic'],
  default_presenter: {
    avatar_id: 'avatar-maya',
    voice_id: 'voice-warm-guide',
  },
  video_url: '/api/tutorials/oms-first-track-create/video',
  vtt_url: '/api/tutorials/oms-first-track-create/captions.vtt',
  poster_url: '/api/tutorials/oms-first-track-create/poster',
};

describe('Video Tutorials hub & TutorialPopupPlayer', () => {
  beforeEach(() => {
    vi.spyOn(api.wiki, 'list').mockResolvedValue([
      { slug: 'user-guide', title: 'User Guide', available: true },
    ]);
    vi.spyOn(api.wiki, 'get').mockResolvedValue({
      slug: 'user-guide',
      title: 'User Guide',
      markdown: '# User Guide\n\nWelcome to Open Music Studio.',
      html: '<h1>User Guide</h1>',
      headings: [{ level: 1, text: 'User Guide', id: 'user-guide' }],
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders graceful empty state in WikiView when no tutorials are mounted', async () => {
    vi.spyOn(api.tutorials, 'list').mockResolvedValue({
      available: false,
      generated_at: null,
      tutorials: [],
    });

    const { container } = render(<WikiView />);
    expect(await screen.findByTestId('wiki-tutorials-empty')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(container.querySelector('video')).toBeNull();
  });

  it('renders tutorial cards in WikiView and invokes onWatchTutorial on click', async () => {
    vi.spyOn(api.tutorials, 'list').mockResolvedValue({
      available: true,
      generated_at: '2026-12-28T00:00:00Z',
      tutorials: [sampleTutorial],
    });
    const onWatchTutorial = vi.fn();

    render(<WikiView onWatchTutorial={onWatchTutorial} />);
    await waitFor(() => {
      expect(screen.getByText('Create Your First Track')).toBeTruthy();
    });

    const poster = screen.getByAltText('Create Your First Track preview poster') as HTMLImageElement;
    expect(poster.getAttribute('src')).toBe('/api/tutorials/oms-first-track-create/poster');
    expect(screen.getByText('1:35')).toBeTruthy();
    expect(screen.getByText('2 chapters')).toBeTruthy();
    expect(screen.getByText('AI-generated presenter')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /Watch in Popup/i }));
    expect(onWatchTutorial).toHaveBeenCalledWith(sampleTutorial);
  });

  it('renders WikiView and TutorialPopupPlayer cleanly with null poster_url and vtt_url', async () => {
    const nullAssetTutorial: TutorialItemOut = {
      ...sampleTutorial,
      poster_url: null,
      vtt_url: null,
    };
    vi.spyOn(api.tutorials, 'list').mockResolvedValue({
      available: true,
      generated_at: '2026-12-28T00:00:00Z',
      tutorials: [nullAssetTutorial],
    });

    const { container: wikiContainer } = render(<WikiView />);
    await waitFor(() => {
      expect(screen.getByText('Create Your First Track')).toBeTruthy();
    });
    expect(wikiContainer.querySelector('img')).toBeNull();

    const { container: playerContainer } = render(
      <TutorialPopupPlayer tutorial={nullAssetTutorial} onClose={vi.fn()} />,
    );
    const video = playerContainer.querySelector('video') as HTMLVideoElement;
    expect(video.hasAttribute('poster')).toBe(false);
    expect(video.querySelector('track')).toBeNull();
  });

  it('falls back to canonical URLs on unsafe values and sanitizes bidi/tag chars and malformed chapters', async () => {
    const unsafeUrls = [
      '/api/tutorials/../admin/users',
      '/api/tutorials/%2e%2e/secret',
      '/api/tutorials/oms-first-track-create/video?x=1',
      '/api/tutorials/oms-first-track-create/video#y',
      123 as unknown as string,
    ];

    for (const badUrl of unsafeUrls) {
      const badTutorial: TutorialItemOut = {
        ...sampleTutorial,
        title: 'Safe\u202eTitle\u200b\u{E0041}',
        video_url: badUrl,
        vtt_url: badUrl,
        poster_url: badUrl,
        chapters: 'not-an-array' as unknown as TutorialItemOut['chapters'],
      };
      vi.spyOn(api.tutorials, 'list').mockResolvedValueOnce({
        available: true,
        generated_at: '2026-12-28T00:00:00Z',
        tutorials: [badTutorial],
      });

      const { container: wikiContainer, unmount: unmountWiki } = render(<WikiView />);
      await waitFor(() => {
        expect(screen.getByText('SafeTitle')).toBeTruthy();
      });
      const img = wikiContainer.querySelector('img');
      if (typeof badUrl === 'string') {
        expect(img?.getAttribute('src')).toBe('/api/tutorials/oms-first-track-create/poster');
      } else {
        expect(img).toBeNull();
      }
      expect(screen.getByText('0 chapters')).toBeTruthy();
      unmountWiki();

      const { container: playerContainer, unmount: unmountPlayer } = render(
        <TutorialPopupPlayer tutorial={badTutorial} onClose={vi.fn()} />,
      );
      const video = playerContainer.querySelector('video') as HTMLVideoElement;
      expect(video.getAttribute('src')).toBe('/api/tutorials/oms-first-track-create/video');
      const track = video.querySelector('track');
      if (typeof badUrl === 'string') {
        expect(video.getAttribute('poster')).toBe('/api/tutorials/oms-first-track-create/poster');
        expect(track?.getAttribute('src')).toBe('/api/tutorials/oms-first-track-create/captions.vtt');
      } else {
        expect(video.hasAttribute('poster')).toBe(false);
        expect(track).toBeNull();
      }
      expect(screen.getByTitle('SafeTitle').textContent).toBe('SafeTitle');
      unmountPlayer();
    }
  });

  it('ignores non-finite chapter start_sec, sanitizes chapter titles, and pauses video on pauseSignal', () => {
    const weirdTutorial: TutorialItemOut = {
      ...sampleTutorial,
      chapters: [
        { scene_id: 'bad', title: 'Bad\u202eChap\u{E0042}', start_sec: Number.NaN, end_sec: 10 },
      ],
    };

    const { container, rerender } = render(
      <TutorialPopupPlayer tutorial={weirdTutorial} onClose={vi.fn()} pauseSignal={0} />,
    );
    const video = container.querySelector('video') as HTMLVideoElement;
    Object.defineProperty(video, 'paused', { configurable: true, get: () => false });
    const pauseSpy = vi.spyOn(video, 'pause').mockImplementation(() => undefined);
    const playSpy = vi.spyOn(video, 'play').mockImplementation(() => Promise.resolve());

    video.currentTime = 12;
    fireEvent.click(screen.getByRole('button', { name: /BadChap/i }));
    expect(video.currentTime).toBe(12);
    expect(playSpy).not.toHaveBeenCalled();

    rerender(
      <TutorialPopupPlayer tutorial={weirdTutorial} onClose={vi.fn()} pauseSignal={1} />,
    );
    expect(pauseSpy).toHaveBeenCalledTimes(1);
  });

  it('renders TutorialPopupPlayer with video, track, disclosure badge, chapter seek, minimize, play callback, and Escape close', () => {
    const onClose = vi.fn();
    const onVideoPlay = vi.fn();

    const { container } = render(
      <TutorialPopupPlayer
        tutorial={sampleTutorial}
        onClose={onClose}
        onVideoPlay={onVideoPlay}
      />,
    );

    const region = screen.getByTestId('tutorial-popup-player');
    expect(region.getAttribute('role')).toBe('region');
    expect(screen.getByTestId('tutorial-synthetic-badge').textContent).toBe('AI-generated presenter');

    const video = container.querySelector('video') as HTMLVideoElement;
    expect(video).toBeTruthy();
    expect(video.getAttribute('src')).toBe('/api/tutorials/oms-first-track-create/video');
    expect(video.getAttribute('poster')).toBe('/api/tutorials/oms-first-track-create/poster');
    const playSpy = vi.spyOn(video, 'play').mockImplementation(() => Promise.resolve());

    const track = video.querySelector('track') as HTMLTrackElement;
    expect(track).toBeTruthy();
    expect(track.getAttribute('kind')).toBe('captions');
    expect(track.getAttribute('src')).toBe('/api/tutorials/oms-first-track-create/captions.vtt');

    // Fire play event -> pauses background audio callback
    fireEvent.play(video);
    expect(onVideoPlay).toHaveBeenCalledTimes(1);

    // Click chapter pill -> seeks and calls play()
    fireEvent.click(screen.getByRole('button', { name: /Write Prompt/i }));
    expect(video.currentTime).toBe(30);
    expect(playSpy).toHaveBeenCalled();

    // Minimize keeps <video> mounted and toggles class
    fireEvent.click(screen.getByRole('button', { name: /Minimize tutorial player/i }));
    expect(region.className).toContain('is-minimized');
    expect(container.querySelector('video')).toBe(video);

    // Expand restores player
    fireEvent.click(screen.getByRole('button', { name: /Expand tutorial player/i }));
    expect(region.className).not.toContain('is-minimized');

    // Escape closes popup
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('includes /tutorials action in ActionPalette', () => {
    const onRunAction = vi.fn();
    render(
      <ActionPalette
        open
        activeTrack={null}
        pinnedIds={[]}
        onClose={vi.fn()}
        onRunAction={onRunAction}
        onTogglePin={vi.fn()}
      />,
    );
    const search = screen.getByLabelText('Search studio actions');
    fireEvent.change(search, { target: { value: '/tutorials' } });
    expect(screen.getByText('Video Tutorials')).toBeTruthy();
    fireEvent.keyDown(search, { key: 'Enter' });
    expect(onRunAction).toHaveBeenCalledWith('tutorials');
  });
});
