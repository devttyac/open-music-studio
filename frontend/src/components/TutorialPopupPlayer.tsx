/**
 * Floating persistent bottom-right Picture-in-Picture video tutorial popup player.
 * Keeps the `<video>` element mounted across minimize/expand so playback position is preserved.
 */

import React, { useEffect, useRef, useState } from 'react';
import { Maximize2, Minimize2, Pause, Play, X } from 'lucide-react';
import { api, safeExactTutorialUrl, sanitizeTutorialDisplayText } from '../api/client';
import type { TutorialItemOut } from '../types/api';
import { formatTimecode } from '../utils/format';

export interface TutorialPopupPlayerProps {
  tutorial: TutorialItemOut | null;
  onClose: () => void;
  onVideoPlay?: () => void;
  pauseSignal?: number;
}

export const TutorialPopupPlayer: React.FC<TutorialPopupPlayerProps> = ({
  tutorial,
  onClose,
  onVideoPlay,
  pauseSignal = 0,
}) => {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [minimized, setMinimized] = useState(false);
  const [isPlaying, setIsPlaying] = useState(false);
  const [currentTimeSec, setCurrentTimeSec] = useState(0);

  useEffect(() => {
    setMinimized(false);
    setIsPlaying(false);
    setCurrentTimeSec(0);
  }, [tutorial?.slug]);

  useEffect(() => {
    if (!pauseSignal || pauseSignal <= 0) return;
    const el = videoRef.current;
    if (el && !el.paused) {
      el.pause();
    }
    setIsPlaying(false);
  }, [pauseSignal]);

  useEffect(() => {
    if (!tutorial) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName?.toUpperCase() || '';
      const isEditable =
        tag === 'INPUT' ||
        tag === 'TEXTAREA' ||
        tag === 'SELECT' ||
        Boolean(target?.isContentEditable);
      if (isEditable) return;
      const otherDialogOpen = Boolean(
        document.querySelector('[role="dialog"], dialog[open]'),
      );
      if (otherDialogOpen) return;
      e.preventDefault();
      onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [tutorial, onClose]);

  if (!tutorial) return null;

  const safeTitle = sanitizeTutorialDisplayText(tutorial.title);
  const chapters = Array.isArray(tutorial.chapters) ? tutorial.chapters : [];
  const videoSrc = safeExactTutorialUrl(tutorial.video_url, api.tutorials.videoUrl(tutorial.slug));
  const posterSrc =
    typeof tutorial.poster_url === 'string' && tutorial.poster_url.length > 0
      ? safeExactTutorialUrl(tutorial.poster_url, api.tutorials.posterUrl(tutorial.slug))
      : undefined;
  const vttSrc =
    typeof tutorial.vtt_url === 'string' && tutorial.vtt_url.length > 0
      ? safeExactTutorialUrl(tutorial.vtt_url, api.tutorials.captionsUrl(tutorial.slug))
      : null;

  const handleTogglePlay = () => {
    const el = videoRef.current;
    if (!el) return;
    if (el.paused) {
      try {
        const result = el.play();
        if (result && typeof result.catch === 'function') {
          result.catch(() => undefined);
        }
      } catch {
        // Ignore playback errors in restricted/headless contexts
      }
    } else {
      el.pause();
    }
  };

  const handleSeekChapter = (startSec: number) => {
    if (!Number.isFinite(startSec)) return;
    const el = videoRef.current;
    if (!el) return;
    const safeStart = Math.max(0, startSec);
    el.currentTime = safeStart;
    setCurrentTimeSec(safeStart);
    try {
      const result = el.play();
      if (result && typeof result.catch === 'function') {
        result.catch(() => undefined);
      }
    } catch {
      // Ignore playback errors in restricted/headless contexts
    }
  };

  const activeChapterIndex = chapters.findIndex(
    (ch) => currentTimeSec >= ch.start_sec && currentTimeSec < ch.end_sec,
  );

  return (
    <section
      className={`tutorial-popup${minimized ? ' is-minimized' : ''}`}
      data-testid="tutorial-popup-player"
      role="region"
      aria-label={`Tutorial video player: ${safeTitle}`}
    >
      <div className="tutorial-popup-header">
        <div className="tutorial-popup-title-wrap">
          <strong className="tutorial-popup-title" title={safeTitle}>
            {safeTitle}
          </strong>
          {tutorial.synthetic_media_disclosure && (
            <span
              className="badge badge-slate"
              data-testid="tutorial-synthetic-badge"
            >
              AI-generated presenter
            </span>
          )}
        </div>
        <div className="tutorial-popup-controls">
          {minimized && (
            <button
              type="button"
              className="btn btn-icon btn-ghost btn-sm"
              aria-label={isPlaying ? 'Pause tutorial video' : 'Play tutorial video'}
              onClick={handleTogglePlay}
            >
              {isPlaying ? <Pause size={14} /> : <Play size={14} />}
            </button>
          )}
          <button
            type="button"
            className="btn btn-icon btn-ghost btn-sm"
            aria-label={minimized ? 'Expand tutorial player' : 'Minimize tutorial player'}
            aria-expanded={!minimized}
            onClick={() => setMinimized((prev) => !prev)}
          >
            {minimized ? <Maximize2 size={14} /> : <Minimize2 size={14} />}
          </button>
          <button
            type="button"
            className="btn btn-icon btn-ghost btn-sm"
            aria-label="Close tutorial player"
            onClick={onClose}
          >
            <X size={14} />
          </button>
        </div>
      </div>

      <div className="tutorial-popup-body">
        <video
          ref={videoRef}
          className="tutorial-popup-video"
          controls
          playsInline
          preload="metadata"
          {...(posterSrc ? { poster: posterSrc } : {})}
          src={videoSrc}
          onPlay={() => {
            setIsPlaying(true);
            onVideoPlay?.();
          }}
          onPause={() => setIsPlaying(false)}
          onEnded={() => setIsPlaying(false)}
          onTimeUpdate={(e) => setCurrentTimeSec(e.currentTarget.currentTime)}
        >
          {vttSrc && (
            <track
              kind="captions"
              src={vttSrc}
              srcLang="en"
              label="English"
              default
            />
          )}
        </video>

        {chapters.length > 0 && (
          <div className="tutorial-chapters" role="group" aria-label="Tutorial chapters">
            {chapters.map((chapter, idx) => {
              const safeChapterTitle = sanitizeTutorialDisplayText(chapter.title);
              const isActive =
                activeChapterIndex === idx ||
                (activeChapterIndex === -1 &&
                  idx === chapters.length - 1 &&
                  Number.isFinite(chapter.start_sec) &&
                  currentTimeSec >= chapter.start_sec);
              return (
                <button
                  key={`${chapter.scene_id || idx}-${chapter.start_sec}`}
                  type="button"
                  className={`tutorial-chapter-btn${isActive ? ' is-active' : ''}`}
                  aria-pressed={isActive}
                  onClick={() => handleSeekChapter(chapter.start_sec)}
                >
                  <span className="mono">{formatTimecode(chapter.start_sec)}</span>
                  <span>{safeChapterTitle}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
};
