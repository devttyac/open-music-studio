/**
 * Batch Queue View:
 * - Bulk Batch creation supporting JSON or CSV input + Sample Template button + Auto-Drain GPU on completion toggle
 * - Batch list with live progress bars + Pause / Resume / Cancel Remaining controls
 */

import React, { useEffect, useState } from 'react';
import { FileCode, Pause, Play, Plus, XCircle } from 'lucide-react';
import { api } from '../api/client';
import type { BatchItemSpec, BatchJobOut, UserProfileOut } from '../types/api';
import { extractErrorMessage, formatDateTime } from '../utils/format';

const SAMPLE_JSON = JSON.stringify(
  [
    {
      job_type: 'text2music',
      mode: 'simple',
      title: 'Morning Tape Sketch',
      caption: 'Warm lo-fi Rhodes electric piano with brushed snare at 92 BPM',
      duration: 30,
      bpm: 92,
    },
    {
      job_type: 'text2music',
      mode: 'custom',
      title: 'Neon Highway Run',
      style_prompt: 'analog synthwave, crisp snare, driving arpeggio bass',
      lyrics: '[Verse]\nHeadlights trace the coastal rain\n[Chorus]\nKeep the rhythm in the lane',
      duration: 45,
      bpm: 118,
    },
  ],
  null,
  2,
);

const SAMPLE_CSV = [
  'job_type,mode,title,caption,style_prompt,bpm,duration',
  'text2music,simple,Sunrise Acoustic,Gentle fingerpicked nylon guitar ballad,warm acoustic studio,96,30',
  'text2music,simple,Late Night Pulse,Deep minimal house groove with warm sub bass,analog house,122,40',
].join('\n');

export interface BatchQueueViewProps {
  user: UserProfileOut;
  workspaceId: string;
  refreshSignal: number;
}

export const BatchQueueView: React.FC<BatchQueueViewProps> = ({ user, workspaceId, refreshSignal }) => {
  const isAdmin = user.role === 'admin';
  const [batches, setBatches] = useState<BatchJobOut[]>([]);
  const [name, setName] = useState('Studio Batch Run');
  const [format, setFormat] = useState<'json' | 'csv'>('json');
  const [payloadText, setPayloadText] = useState(SAMPLE_JSON);
  const [autoShutdownGpu, setAutoShutdownGpu] = useState(isAdmin);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    setAutoShutdownGpu(isAdmin);
  }, [isAdmin]);
  const [busyBatchId, setBusyBatchId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadBatches = async () => {
    try {
      const data = await api.batches.list(workspaceId);
      setBatches(data);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to load batch queue'));
    }
  };

  useEffect(() => {
    void loadBatches();
  }, [workspaceId, refreshSignal]);

  const handleLoadSample = (targetFormat: 'json' | 'csv') => {
    setFormat(targetFormat);
    setPayloadText(targetFormat === 'json' ? SAMPLE_JSON : SAMPLE_CSV);
  };

  const handleCreateBatch = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    setSubmitting(true);
    try {
      if (format === 'json') {
        let parsed: unknown;
        try {
          parsed = JSON.parse(payloadText);
        } catch {
          throw new Error('JSON payload is not valid JSON');
        }
        if (!Array.isArray(parsed) || parsed.length === 0) {
          throw new Error('JSON batch must be a non-empty array of item specifications');
        }
        const created = await api.batches.create({
          workspace_id: workspaceId,
          name: name.trim() || 'JSON Batch',
          source_format: 'json',
          auto_shutdown_gpu: isAdmin ? autoShutdownGpu : false,
          items: parsed as BatchItemSpec[],
        });
        setNotice(`Created batch "${created.name}" with ${created.total_items} queued jobs.`);
      } else {
        const created = await api.batches.create({
          workspace_id: workspaceId,
          name: name.trim() || 'CSV Batch',
          source_format: 'csv',
          auto_shutdown_gpu: isAdmin ? autoShutdownGpu : false,
          csv_text: payloadText,
        });
        setNotice(`Created CSV batch "${created.name}" with ${created.total_items} queued jobs.`);
      }
      await loadBatches();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to submit batch'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleBatchAction = async (batchId: string, action: 'pause' | 'resume' | 'cancel') => {
    setBusyBatchId(batchId);
    setError(null);
    try {
      if (action === 'pause') await api.batches.pause(batchId);
      else if (action === 'resume') await api.batches.resume(batchId);
      else await api.batches.cancelRemaining(batchId);
      await loadBatches();
    } catch (err) {
      setError(extractErrorMessage(err, `Failed to ${action} batch`));
    } finally {
      setBusyBatchId(null);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Batch Queue</h1>
          <p className="page-subtitle">
            Import JSON or CSV generation queues with round-robin multi-user fairness and optional GPU auto-drain.
          </p>
        </div>
      </div>

      {!user.quota.can_use_batch && (
        <div className="banner banner-warn">Bulk batch queueing is disabled for your account quota.</div>
      )}
      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}
      {notice && <div className="banner banner-ok">{notice}</div>}

      <form className="card" onSubmit={(e) => void handleCreateBatch(e)}>
        <div className="card-header">
          <h2 className="card-title">Create Bulk Batch</h2>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <div className="segmented" role="tablist" aria-label="Batch import format">
              <button
                type="button"
                role="tab"
                aria-selected={format === 'json'}
                className={`segmented-btn${format === 'json' ? ' is-active' : ''}`}
                onClick={() => handleLoadSample('json')}
              >
                JSON
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={format === 'csv'}
                className={`segmented-btn${format === 'csv' ? ' is-active' : ''}`}
                onClick={() => handleLoadSample('csv')}
              >
                CSV
              </button>
            </div>

            <button
              type="button"
              className="btn btn-sm"
              onClick={() => handleLoadSample(format)}
            >
              <FileCode size={14} />
              <span>Load Sample Template</span>
            </button>
          </div>
        </div>

        <div className="grid-2">
          <label className="field">
            <span className="field-label">Batch Name</span>
            <input
              type="text"
              className="input"
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>

          {isAdmin && (
            <label
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 8,
                alignSelf: 'end',
                paddingBottom: 9,
                cursor: 'pointer',
                fontSize: 13,
              }}
            >
              <input
                type="checkbox"
                checked={autoShutdownGpu}
                onChange={(e) => setAutoShutdownGpu(e.target.checked)}
              />
              <span>Auto-drain &amp; shut down GPU worker when batch finishes</span>
            </label>
          )}
        </div>

        <label className="field">
          <span className="field-label">{format === 'json' ? 'JSON Array Specification' : 'CSV Rows (header required)'}</span>
          <textarea
            className="textarea mono"
            style={{ minHeight: 160, fontSize: 12 }}
            value={payloadText}
            onChange={(e) => setPayloadText(e.target.value)}
          />
        </label>

        <div>
          <button
            type="submit"
            className="btn btn-primary"
            disabled={submitting || !user.quota.can_use_batch}
          >
            <Plus size={15} />
            <span>{submitting ? 'Submitting Batch...' : 'Submit Batch Queue'}</span>
          </button>
        </div>
      </form>

      <section className="card">
        <div className="card-header">
          <h2 className="card-title">Active &amp; Recent Batches ({batches.length})</h2>
        </div>

        {batches.length === 0 ? (
          <div className="banner">No batches submitted in this workspace yet.</div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            {batches.map((b) => {
              const done = b.completed_items + b.failed_items;
              const pct = b.total_items > 0 ? Math.min(100, Math.round((done / b.total_items) * 100)) : 0;
              const isTerminal =
                b.status === 'completed' || b.status === 'cancelled' || b.status === 'partial_failed';
              const busy = busyBatchId === b.id;

              return (
                <article key={b.id} className="take-card">
                  <div className="take-row">
                    <div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <strong>{b.name}</strong>
                        <span
                          className={`badge${
                            b.status === 'completed'
                              ? ' badge-ok'
                              : b.status === 'paused'
                                ? ' badge-warn'
                                : b.status === 'cancelled' || b.status === 'partial_failed'
                                  ? ' badge-danger'
                                  : ' badge-slate'
                          }`}
                        >
                          {b.status}
                        </span>
                        <span className="badge">{b.source_format.toUpperCase()}</span>
                        {b.auto_shutdown_gpu && <span className="badge badge-accent">Auto-Shutdown GPU</span>}
                      </div>
                      <div className="mono" style={{ fontSize: 11.5, color: 'var(--fg-muted)', marginTop: 3 }}>
                        {b.completed_items}/{b.total_items} completed · {b.failed_items} failed · Created{' '}
                        {formatDateTime(b.created_at)}
                      </div>
                    </div>

                    {!isTerminal && (
                      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                        {b.status === 'paused' ? (
                          <button
                            type="button"
                            className="btn btn-sm btn-slate"
                            disabled={busy}
                            onClick={() => void handleBatchAction(b.id, 'resume')}
                          >
                            <Play size={13} />
                            <span>Resume</span>
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-sm"
                            disabled={busy}
                            onClick={() => void handleBatchAction(b.id, 'pause')}
                          >
                            <Pause size={13} />
                            <span>Pause</span>
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn btn-sm btn-danger"
                          disabled={busy}
                          onClick={() => void handleBatchAction(b.id, 'cancel')}
                        >
                          <XCircle size={13} />
                          <span>Cancel Remaining</span>
                        </button>
                      </div>
                    )}
                  </div>

                  <div className="progress-track">
                    <div
                      className={`progress-fill${b.failed_items > 0 ? ' is-warn' : ''}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
};
