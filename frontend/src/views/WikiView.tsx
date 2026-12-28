/**
 * In-App Help & Operations Wiki View:
 * - Fetches `/api/wiki` and `/api/wiki/{slug}` (User Guide, Operations & Deployment, Security & MFA)
 * - Renders Markdown purely as structured React elements via SafeMarkdown (zero raw HTML injection)
 * - Includes heading Table of Contents and instant keyword filter
 */

import React, { useEffect, useMemo, useState } from 'react';
import { BookOpen, Film, Play } from 'lucide-react';
import { api, safeExactTutorialUrl, sanitizeTutorialDisplayText } from '../api/client';
import type { TutorialItemOut, WikiPageDetail, WikiPageSummary } from '../types/api';
import { extractErrorMessage, formatTimecode } from '../utils/format';
import { SafeMarkdown } from '../utils/markdown';

export interface WikiViewProps {
  onWatchTutorial?: (tutorial: TutorialItemOut) => void;
}

export const WikiView: React.FC<WikiViewProps> = ({ onWatchTutorial }) => {
  const [pages, setPages] = useState<WikiPageSummary[]>([]);
  const [activeSlug, setActiveSlug] = useState<string>('user-guide');
  const [pageDetail, setPageDetail] = useState<WikiPageDetail | null>(null);
  const [filterText, setFilterText] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [tutorials, setTutorials] = useState<TutorialItemOut[]>([]);
  const [tutorialsLoading, setTutorialsLoading] = useState(true);

  useEffect(() => {
    api.wiki
      .list()
      .then((list) => {
        setPages(list);
        if (list.length > 0 && !list.some((p) => p.slug === activeSlug)) {
          setActiveSlug(list[0].slug);
        }
      })
      .catch((err) => setError(extractErrorMessage(err, 'Failed to load wiki index')));
  }, []);

  useEffect(() => {
    let cancelled = false;
    setTutorialsLoading(true);
    api.tutorials
      .list()
      .then((catalog) => {
        if (!cancelled) {
          setTutorials(catalog.available && Array.isArray(catalog.tutorials) ? catalog.tutorials : []);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setTutorials([]);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setTutorialsLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!activeSlug) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    api.wiki
      .get(activeSlug)
      .then((detail) => {
        if (!cancelled) setPageDetail(detail);
      })
      .catch((err) => {
        if (!cancelled) setError(extractErrorMessage(err, 'Failed to load wiki article'));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [activeSlug]);

  const filteredMarkdown = useMemo(() => {
    if (!pageDetail) return '';
    const q = filterText.trim().toLowerCase();
    if (!q) return pageDetail.markdown;
    const matchedLines = pageDetail.markdown
      .split(/\r?\n/)
      .filter((line) => line.startsWith('#') || line.toLowerCase().includes(q));
    return matchedLines.join('\n');
  }, [pageDetail, filterText]);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Help &amp; Ops Wiki</h1>
          <p className="page-subtitle">
            Built-in User Guide, Deployment &amp; GPU Worker Operations, and Security / MFA documentation.
          </p>
        </div>

        <input
          type="search"
          className="input"
          style={{ width: 260 }}
          aria-label="Filter wiki content"
          placeholder="Filter sections in article..."
          value={filterText}
          onChange={(e) => setFilterText(e.target.value)}
        />
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}

      <section className="card" data-testid="wiki-tutorials-section" aria-label="Video Tutorials">
        <div className="card-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Film size={16} aria-hidden="true" />
            <h2 className="card-title">Video Tutorials</h2>
          </div>
          {!tutorialsLoading && tutorials.length > 0 && (
            <span className="badge badge-slate">{tutorials.length} walkthrough{tutorials.length === 1 ? '' : 's'}</span>
          )}
        </div>

        {tutorialsLoading ? (
          <div style={{ fontSize: 13, color: 'var(--fg-muted)' }}>Checking for rendered video tutorials...</div>
        ) : tutorials.length > 0 ? (
          <div className="tutorial-grid">
            {tutorials.map((tutorial) => {
              const safeTitle = sanitizeTutorialDisplayText(tutorial.title);
              const chapters = Array.isArray(tutorial.chapters) ? tutorial.chapters : [];
              const posterSrc =
                typeof tutorial.poster_url === 'string' && tutorial.poster_url.length > 0
                  ? safeExactTutorialUrl(tutorial.poster_url, api.tutorials.posterUrl(tutorial.slug))
                  : null;
              return (
                <div key={tutorial.slug} className="tutorial-card">
                  {posterSrc && (
                    <img
                      className="tutorial-card-poster"
                      src={posterSrc}
                      alt={`${safeTitle} preview poster`}
                      loading="lazy"
                    />
                  )}
                  <div className="tutorial-card-body">
                    <strong className="tutorial-card-title">{safeTitle}</strong>
                    <div className="tutorial-card-meta">
                      <span className="mono">{formatTimecode(tutorial.duration_sec)}</span>
                      <span>
                        {chapters.length} chapter{chapters.length === 1 ? '' : 's'}
                      </span>
                      {tutorial.synthetic_media_disclosure && (
                        <span className="badge badge-slate">AI-generated presenter</span>
                      )}
                    </div>
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      onClick={() => onWatchTutorial?.(tutorial)}
                    >
                      <Play size={13} />
                      <span>Watch in Popup</span>
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="banner" data-testid="wiki-tutorials-empty">
            No rendered walkthrough videos are mounted yet. Use <code>tutorial-craft</code> with the starter
            storyboards under <code>tutorials/storyboards/</code> to render MP4 tutorials into{' '}
            <code>tutorials/rendered/</code> (mounted read-only at <code>TUTORIALS_ROOT</code>).
          </div>
        )}
      </section>

      <div className="wiki-layout">
        <aside className="card" style={{ padding: 14 }}>
          <strong style={{ fontSize: 12, textTransform: 'uppercase', color: 'var(--fg-muted)' }}>
            Documentation
          </strong>
          <nav style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            {pages.map((p) => (
              <button
                key={p.slug}
                type="button"
                className={`nav-btn${activeSlug === p.slug ? ' is-active' : ''}`}
                onClick={() => {
                  setActiveSlug(p.slug);
                  setFilterText('');
                }}
              >
                <BookOpen size={15} />
                <span>{p.title}</span>
              </button>
            ))}
          </nav>

          {pageDetail && pageDetail.headings.length > 0 && (
            <div style={{ marginTop: 10, paddingTop: 10, borderTop: '1px solid var(--border)' }}>
              <strong style={{ fontSize: 11.5, textTransform: 'uppercase', color: 'var(--fg-muted)' }}>
                On This Page
              </strong>
              <ul style={{ listStyle: 'none', padding: 0, margin: '8px 0 0', display: 'flex', flexDirection: 'column', gap: 4 }}>
                {pageDetail.headings.slice(0, 14).map((h) => (
                  <li key={`${h.id}-${h.text}`} style={{ paddingLeft: Math.max(0, (h.level - 1) * 10) }}>
                    <a
                      href={`#${h.id}`}
                      style={{ fontSize: 12, color: 'var(--fg-muted)', textDecoration: 'none' }}
                    >
                      {h.text}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </aside>

        <article className="card">
          {loading ? (
            <div className="banner">Loading documentation...</div>
          ) : pageDetail ? (
            <SafeMarkdown markdown={filteredMarkdown} />
          ) : (
            <div className="banner">Select a guide from the sidebar.</div>
          )}
        </article>
      </div>
    </div>
  );
};
