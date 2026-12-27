/**
 * Stats & Usage View:
 * - Personal telemetry: API p50/p95 latency, job phase latencies, job count & success rate, CU burn vs budget, disk MB vs quota
 * - Admin Global telemetry: studio totals, per-user usage breakdown, and live GPU worker telemetry
 */

import React, { useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { ApiError, api } from '../api/client';
import type { GlobalStatsOut, MyStatsOut, UserProfileOut } from '../types/api';
import { extractErrorMessage, formatBytes, formatDateTime, formatTimecode } from '../utils/format';

export interface StatsViewProps {
  user: UserProfileOut;
}

export const StatsView: React.FC<StatsViewProps> = ({ user }) => {
  const [myStats, setMyStats] = useState<MyStatsOut | null>(null);
  const [globalStats, setGlobalStats] = useState<GlobalStatsOut | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadStats = async () => {
    setLoading(true);
    setError(null);
    try {
      const personal = await api.stats.me();
      setMyStats(personal);
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to fetch usage statistics'));
      setLoading(false);
      return;
    }

    if (user.role === 'admin') {
      try {
        const glob = await api.stats.global();
        setGlobalStats(glob);
      } catch (err) {
        setGlobalStats(null);
        if (err instanceof ApiError && err.status === 404) {
          setError('Global admin stats are disabled on the external guest listener. Use the private studio URL.');
        } else {
          setError(extractErrorMessage(err, 'Failed to fetch global admin statistics'));
        }
      }
    } else {
      setGlobalStats(null);
    }
    setLoading(false);
  };

  useEffect(() => {
    void loadStats();
  }, [user.role]);

  const apiP50 = myStats?.api_http_latency?.p50_ms ?? myStats?.api_http_latency?.p50 ?? 0;
  const apiP95 = myStats?.api_http_latency?.p95_ms ?? myStats?.api_http_latency?.p95 ?? 0;

  const cuPct = myStats
    ? Math.min(100, Math.round((myStats.estimated_cu_month / Math.max(0.01, myStats.monthly_cu_budget)) * 100))
    : 0;
  const diskPct = myStats
    ? Math.min(100, Math.round((myStats.disk_used_mb / Math.max(1, myStats.disk_quota_mb)) * 100))
    : 0;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Stats &amp; Usage</h1>
          <p className="page-subtitle">
            Compute Unit (CU) spend, storage quotas, API &amp; GPU latency percentiles, and worker telemetry.
          </p>
        </div>

        <button type="button" className="btn btn-sm" onClick={() => void loadStats()}>
          <RefreshCw size={14} />
          <span>Refresh</span>
        </button>
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}

      {loading && !myStats ? (
        <div className="banner">Loading telemetry...</div>
      ) : (
        myStats && (
          <>
            <div className="grid-4">
              <div className="metric-card">
                <span className="metric-label">Jobs Completed / Total</span>
                <span className="metric-value mono">
                  {myStats.completed_jobs} / {myStats.jobs_total}
                </span>
                <span className="metric-sub">
                  Success rate {myStats.success_rate_pct}% · {myStats.tracks_created} tracks
                </span>
              </div>

              <div className="metric-card">
                <span className="metric-label">Monthly CU Burn</span>
                <span className="metric-value mono">
                  {myStats.estimated_cu_month.toFixed(2)} CU
                </span>
                <div className="progress-track">
                  <div
                    className={`progress-fill${cuPct > 85 ? ' is-danger' : cuPct > 70 ? ' is-warn' : ''}`}
                    style={{ width: `${cuPct}%` }}
                  />
                </div>
                <span className="metric-sub">
                  Today {myStats.estimated_cu_today.toFixed(2)} · Budget {myStats.monthly_cu_budget} CU
                </span>
              </div>

              <div className="metric-card">
                <span className="metric-label">Storage Used</span>
                <span className="metric-value mono">{myStats.disk_used_mb.toFixed(1)} MB</span>
                <div className="progress-track">
                  <div
                    className={`progress-fill${diskPct > 85 ? ' is-danger' : diskPct > 70 ? ' is-warn' : ''}`}
                    style={{ width: `${diskPct}%` }}
                  />
                </div>
                <span className="metric-sub">Quota {myStats.disk_quota_mb} MB</span>
              </div>

              <div className="metric-card">
                <span className="metric-label">API Latency (p50 / p95)</span>
                <span className="metric-value mono">
                  {Math.round(apiP50)} / {Math.round(apiP95)} ms
                </span>
                <span className="metric-sub">SLO target p95 &lt; 150 ms</span>
              </div>
            </div>

            <section className="card">
              <h2 className="card-title">Job Phase Latencies (ms)</h2>
              <div className="table-wrap">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Phase</th>
                      <th>p50 (ms)</th>
                      <th>p95 (ms)</th>
                    </tr>
                  </thead>
                  <tbody className="mono">
                    <tr>
                      <td>Queue Wait</td>
                      <td>{Math.round(myStats.latencies.queue_wait_ms.p50)}</td>
                      <td>{Math.round(myStats.latencies.queue_wait_ms.p95)}</td>
                    </tr>
                    <tr>
                      <td>GPU Inference</td>
                      <td>{Math.round(myStats.latencies.gpu_infer_ms.p50)}</td>
                      <td>{Math.round(myStats.latencies.gpu_infer_ms.p95)}</td>
                    </tr>
                    <tr>
                      <td>Artifact Upload</td>
                      <td>{Math.round(myStats.latencies.upload_ms.p50)}</td>
                      <td>{Math.round(myStats.latencies.upload_ms.p95)}</td>
                    </tr>
                    <tr>
                      <td>Total End-to-End</td>
                      <td>{Math.round(myStats.latencies.total_ms.p50)}</td>
                      <td>{Math.round(myStats.latencies.total_ms.p95)}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>

            {/* WORKER TELEMETRY */}
            <section className="card">
              <h2 className="card-title">GPU Worker Telemetry</h2>
              {myStats.workers.length === 0 ? (
                <div className="banner">No GPU worker heartbeats recorded yet.</div>
              ) : (
                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Worker ID</th>
                        <th>Status</th>
                        <th>GPU / VRAM</th>
                        <th>Session CU</th>
                        <th>Auto-Off</th>
                        <th>Last Heartbeat</th>
                      </tr>
                    </thead>
                    <tbody>
                      {myStats.workers.map((w) => {
                        const displayStatus = w.status === 'online' && w.busy ? 'busy' : w.status;
                        return (
                          <tr key={w.worker_id}>
                            <td className="mono">{w.worker_id}</td>
                            <td>
                              <span
                                className={`badge${
                                  displayStatus === 'online'
                                    ? ' badge-ok'
                                    : displayStatus === 'busy'
                                      ? ' badge-slate'
                                      : displayStatus === 'draining'
                                        ? ' badge-warn'
                                        : ''
                                }`}
                              >
                                {displayStatus}
                              </span>
                            </td>
                            <td className="mono">
                              {w.gpu_model} ({w.vram_used_mb}/{w.vram_total_mb} MB)
                            </td>
                            <td className="mono">{w.estimated_cu_session.toFixed(3)} CU</td>
                            <td className="mono">
                              {displayStatus === 'online'
                                ? formatTimecode(w.auto_shutdown_remaining_sec)
                                : `${w.idle_shutdown_minutes}m idle limit`}
                            </td>
                            <td style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                              {formatDateTime(w.last_seen_at)}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {/* ADMIN GLOBAL STATS */}
            {user.role === 'admin' && globalStats && (
              <section className="card" aria-label="Global admin statistics">
                <div className="card-header">
                  <h2 className="card-title">Global Studio Totals (Admin)</h2>
                  <span className="badge badge-slate">
                    Free Disk: {formatBytes(globalStats.free_disk_bytes)}
                  </span>
                </div>

                <div className="grid-4">
                  <div className="metric-card">
                    <span className="metric-label">Total Users</span>
                    <span className="metric-value mono">{globalStats.total_users}</span>
                  </div>
                  <div className="metric-card">
                    <span className="metric-label">Queued Jobs</span>
                    <span className="metric-value mono">{globalStats.jobs_queued}</span>
                  </div>
                  <div className="metric-card">
                    <span className="metric-label">All-Time Jobs</span>
                    <span className="metric-value mono">{globalStats.jobs_total}</span>
                  </div>
                  <div className="metric-card">
                    <span className="metric-label">Monthly Global CU</span>
                    <span className="metric-value mono">{globalStats.estimated_cu_month.toFixed(2)}</span>
                  </div>
                </div>

                <div className="table-wrap">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>User</th>
                        <th>Role</th>
                        <th>Status</th>
                        <th>Jobs</th>
                        <th>CU Burned</th>
                        <th>Storage</th>
                      </tr>
                    </thead>
                    <tbody>
                      {globalStats.per_user.map((u) => (
                        <tr key={u.user_id}>
                          <td>
                            <div style={{ fontWeight: 600 }}>{u.display_name}</div>
                            <div style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{u.email}</div>
                          </td>
                          <td>
                            <span className="badge">{u.role}</span>
                          </td>
                          <td>
                            <span className={`badge${u.is_active ? ' badge-ok' : ' badge-danger'}`}>
                              {u.is_active ? 'Active' : 'Disabled'}
                            </span>
                          </td>
                          <td className="mono">
                            {u.completed_jobs}/{u.jobs_total}
                          </td>
                          <td className="mono">{u.estimated_cu_total.toFixed(3)}</td>
                          <td className="mono">
                            {formatBytes(u.disk_used_bytes)} / {u.storage_quota_mb} MB
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        )
      )}
    </div>
  );
};
