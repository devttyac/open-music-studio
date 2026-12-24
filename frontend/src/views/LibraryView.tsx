/** Library View: Full-text search, filter chips (All / Starred / With Stems), Star protection, Play, Open in Studio, Delete (<dialog>). */

import React, { useEffect, useState } from 'react';
import { Download, Play, Search, Sliders, Star, Trash2 } from 'lucide-react';
import { api } from '../api/client';
import type { TrackOut } from '../types/api';
import { extractErrorMessage, formatBytes, formatDateTime, formatEngineProvenance, formatTimecode } from '../utils/format';
import { ConfirmDialog } from '../components/ConfirmDialog';

export interface LibraryViewProps {
  workspaceId: string;
  onPlayTrack: (track: TrackOut) => void;
  onOpenInStudio: (trackId: string) => void;
  onRefreshGlobal: () => Promise<void>;
}

export const LibraryView: React.FC<LibraryViewProps> = ({
  workspaceId,
  onPlayTrack,
  onOpenInStudio,
  onRefreshGlobal,
}) => {
  const [query, setQuery] = useState('');
  const [filterChip, setFilterChip] = useState<'all' | 'starred' | 'stems'>('all');
  const [operationFilter, setOperationFilter] = useState<string>('');
  const [scopeAllWorkspaces, setScopeAllWorkspaces] = useState(false);
  const [tracks, setTracks] = useState<TrackOut[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<TrackOut | null>(null);
  const [deleting, setDeleting] = useState(false);

  const loadLibrary = async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await api.tracks.list({
        workspace_id: scopeAllWorkspaces ? undefined : workspaceId,
        q: query.trim() || undefined,
        starred: filterChip === 'starred' ? true : undefined,
        has_stems: filterChip === 'stems' ? true : undefined,
        operation: operationFilter || undefined,
        limit: 100,
      });
      setTracks(list);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to load library'));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadLibrary();
  }, [workspaceId, filterChip, operationFilter, scopeAllWorkspaces]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    void loadLibrary();
  };

  const handleToggleStar = async (track: TrackOut) => {
    setError(null);
    try {
      const updated = await api.tracks.update(track.id, { is_starred: !track.is_starred });
      setTracks((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
      await onRefreshGlobal();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to update star status'));
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await api.tracks.delete(deleteTarget.id);
      setDeleteTarget(null);
      await loadLibrary();
      await onRefreshGlobal();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to delete track'));
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Library</h1>
          <p className="page-subtitle">
            Search tracks across prompts and lyrics. Starred tracks are protected from scheduled housekeeping cleanup.
          </p>
        </div>
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}

      <div className="card">
        <form onSubmit={handleSearchSubmit} style={{ display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center' }}>
          <div style={{ position: 'relative', flex: '1 1 240px' }}>
            <input
              type="search"
              className="input"
              aria-label="Search library tracks"
              placeholder="Search title, lyrics, or style tags..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
          <button type="submit" className="btn btn-primary">
            <Search size={14} />
            <span>Search</span>
          </button>

          <select
            className="select"
            style={{ width: 160 }}
            aria-label="Filter by operation"
            value={operationFilter}
            onChange={(e) => setOperationFilter(e.target.value)}
          >
            <option value="">All Operations</option>
            <option value="text2music">Text to Music</option>
            <option value="cover">Cover</option>
            <option value="repaint">Repaint</option>
            <option value="extend">Extend</option>
          </select>

          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 13, cursor: 'pointer' }}>
            <input
              type="checkbox"
              checked={scopeAllWorkspaces}
              onChange={(e) => setScopeAllWorkspaces(e.target.checked)}
            />
            <span>All Workspaces</span>
          </label>
        </form>

        <div className="chip-row" role="group" aria-label="Library filters">
          <button
            type="button"
            className={`chip${filterChip === 'all' ? ' is-active' : ''}`}
            onClick={() => setFilterChip('all')}
          >
            All
          </button>
          <button
            type="button"
            className={`chip${filterChip === 'starred' ? ' is-active' : ''}`}
            onClick={() => setFilterChip('starred')}
          >
            Starred (Protected)
          </button>
          <button
            type="button"
            className={`chip${filterChip === 'stems' ? ' is-active' : ''}`}
            onClick={() => setFilterChip('stems')}
          >
            With Stems
          </button>
        </div>

        {loading ? (
          <div className="banner">Loading tracks...</div>
        ) : tracks.length === 0 ? (
          <div className="banner">No tracks match the current filters.</div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Track</th>
                  <th>Operation</th>
                  <th>Duration</th>
                  <th>Size</th>
                  <th>Created</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {tracks.map((track) => (
                  <tr key={track.id}>
                    <td>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        <button
                          type="button"
                          className="btn btn-icon btn-ghost"
                          aria-label={track.is_starred ? 'Unstar track' : 'Star track to protect from cleanup'}
                          aria-pressed={track.is_starred}
                          onClick={() => void handleToggleStar(track)}
                        >
                          <Star
                            size={15}
                            fill={track.is_starred ? 'var(--accent)' : 'none'}
                            color={track.is_starred ? 'var(--accent)' : 'currentColor'}
                          />
                        </button>
                        <div>
                          <div style={{ fontWeight: 600 }}>{track.title}</div>
                          {track.style_prompt && (
                            <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                              {track.style_prompt.slice(0, 72)}
                            </div>
                          )}
                        </div>
                      </div>
                    </td>
                    <td>
                      <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
                        <span className="badge">{track.operation}</span>
                        <span className="badge badge-slate" data-testid="ai-provenance-badge">
                          {formatEngineProvenance(track.engine_id)}
                        </span>
                      </div>
                    </td>
                    <td className="mono">{formatTimecode(track.duration_sec)}</td>
                    <td className="mono">{formatBytes(track.size_bytes)}</td>
                    <td style={{ color: 'var(--fg-muted)', fontSize: 12.5 }}>
                      {formatDateTime(track.created_at)}
                    </td>
                    <td>
                      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                        <button type="button" className="btn btn-sm btn-primary" onClick={() => onPlayTrack(track)}>
                          <Play size={13} />
                          <span>Play</span>
                        </button>
                        <button type="button" className="btn btn-sm btn-slate" onClick={() => onOpenInStudio(track.id)}>
                          <Sliders size={13} />
                          <span>Studio</span>
                        </button>
                        <a className="btn btn-sm" href={api.tracks.audioUrl(track.id, 'wav')} download>
                          <Download size={13} />
                        </a>
                        <button
                          type="button"
                          className="btn btn-sm btn-danger"
                          aria-label={`Delete ${track.title}`}
                          onClick={() => setDeleteTarget(track)}
                        >
                          <Trash2 size={13} />
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title="Delete Track Permanently?"
        confirmLabel="Delete Track"
        confirmTone="danger"
        busy={deleting}
        onConfirm={handleConfirmDelete}
        onClose={() => setDeleteTarget(null)}
      >
        <p style={{ margin: 0, color: 'var(--fg-muted)' }}>
          This permanently removes <strong>{deleteTarget?.title}</strong> and any associated stem WAV files from disk.
        </p>
      </ConfirmDialog>
    </div>
  );
};
