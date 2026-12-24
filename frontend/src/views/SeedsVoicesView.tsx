/**
 * Seeds & Voices View:
 * - File upload (.wav, .mp3, .m4a, .flac <= 50 MB)
 * - In-browser Live Mic Recorder (input device picker, live AnalyserNode RMS meter, Safari/Chromium MIME negotiation)
 * - Seed list with inline audition, "Use as Cover Seed", and native <dialog> delete confirmation
 * - Phase 3-ready Personas / A100 LoRA Voice Profiles section
 */

import React, { useEffect, useRef, useState } from 'react';
import { Mic, Play, Sparkles, Square, Trash2, Upload } from 'lucide-react';
import { api } from '../api/client';
import {
  type AudioDeviceInfo,
  MicRecorderSession,
  type MicRecordingResult,
  enumerateAudioDevices,
  subscribeDeviceChanges,
} from '../audio/engine';
import type { AudioSeedOut, UserProfileOut } from '../types/api';
import { extractErrorMessage, formatBytes, formatDateTime, formatTimecode } from '../utils/format';
import { ConfirmDialog } from '../components/ConfirmDialog';

export interface SeedsVoicesViewProps {
  user: UserProfileOut;
  workspaceId: string;
  seeds: AudioSeedOut[];
  onRefreshSeeds: () => Promise<void>;
  onUseSeedForCover: (seedId: string) => void;
}

export const SeedsVoicesView: React.FC<SeedsVoicesViewProps> = ({
  user,
  workspaceId,
  seeds,
  onRefreshSeeds,
  onUseSeedForCover,
}) => {
  const [uploadTitle, setUploadTitle] = useState('');
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);

  // Mic recorder state
  const recorderRef = useRef<MicRecorderSession | null>(null);
  const [inputs, setInputs] = useState<AudioDeviceInfo[]>([]);
  const [selectedMicId, setSelectedMicId] = useState('');
  const [recording, setRecording] = useState(false);
  const [rmsLevel, setRmsLevel] = useState(0);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [captured, setCaptured] = useState<MicRecordingResult | null>(null);
  const [capturedPreviewUrl, setCapturedPreviewUrl] = useState<string | null>(null);
  const [micTitle, setMicTitle] = useState('Mic Vocal Idea');

  const [previewSeedId, setPreviewSeedId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<AudioSeedOut | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadInputs = async () => {
    const res = await enumerateAudioDevices();
    setInputs(res.inputs);
  };

  useEffect(() => {
    void loadInputs();
    const unsub = subscribeDeviceChanges(() => {
      void loadInputs();
    });
    return () => {
      unsub();
      recorderRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    return () => {
      if (capturedPreviewUrl) URL.revokeObjectURL(capturedPreviewUrl);
    };
  }, [capturedPreviewUrl]);

  const handleUploadSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedFile) return;
    setError(null);
    setNotice(null);
    setUploading(true);
    try {
      await api.seeds.upload({
        file: selectedFile,
        filename: selectedFile.name,
        title: uploadTitle.trim() || undefined,
        workspaceId,
        sourceType: 'upload',
      });
      setSelectedFile(null);
      setUploadTitle('');
      setNotice('Audio seed uploaded, stripped of metadata, and normalized to 48 kHz WAV.');
      await onRefreshSeeds();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to upload audio seed'));
    } finally {
      setUploading(false);
    }
  };

  const handleStartRecording = async () => {
    setError(null);
    setNotice(null);
    setCaptured(null);
    if (capturedPreviewUrl) {
      URL.revokeObjectURL(capturedPreviewUrl);
      setCapturedPreviewUrl(null);
    }
    try {
      const session = new MicRecorderSession();
      recorderRef.current = session;
      await session.start({
        deviceId: selectedMicId || undefined,
        onLevel: setRmsLevel,
        onElapsed: setElapsedSec,
      });
      setRecording(true);
      await loadInputs();
    } catch (err) {
      setError(extractErrorMessage(err, 'Unable to access microphone'));
      setRecording(false);
    }
  };

  const handleStopRecording = async () => {
    const session = recorderRef.current;
    if (!session) return;
    try {
      const result = await session.stop();
      setRecording(false);
      setRmsLevel(0);
      setCaptured(result);
      setCapturedPreviewUrl(URL.createObjectURL(result.blob));
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to stop recording'));
      setRecording(false);
    }
  };

  const handleUploadRecording = async () => {
    if (!captured) return;
    setError(null);
    setUploading(true);
    try {
      await api.seeds.upload({
        file: captured.blob,
        filename: `mic-recording.${captured.extension}`,
        title: micTitle.trim() || 'Mic Recording',
        workspaceId,
        sourceType: 'mic_recording',
      });
      setCaptured(null);
      if (capturedPreviewUrl) {
        URL.revokeObjectURL(capturedPreviewUrl);
        setCapturedPreviewUrl(null);
      }
      setNotice('Microphone recording uploaded and normalized to 48 kHz WAV.');
      await onRefreshSeeds();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to save microphone recording'));
    } finally {
      setUploading(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    setError(null);
    try {
      await api.seeds.delete(deleteTarget.id);
      setDeleteTarget(null);
      await onRefreshSeeds();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to delete audio seed'));
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Seeds &amp; Voices</h1>
          <p className="page-subtitle">
            Upload reference audio or record directly from any connected microphone for ACE-Step 1.5 Covers.
          </p>
        </div>
      </div>

      <div className="banner" data-testid="voice-consent-notice">
        <span>
          <strong>Voice Consent &amp; Processing Notice:</strong> Only upload or record voices and audio clips you own or have explicit consent to process. Reference seeds are temporarily transferred over TLS to your configured GPU worker (e.g., Google Colab) during Cover generation and stored privately on your Studio host.
        </span>
      </div>

      {!user.quota.can_use_covers && (
        <div className="banner banner-warn">
          Cover audio seed uploads are currently disabled for your account quota.
        </div>
      )}

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}
      {notice && <div className="banner banner-ok">{notice}</div>}

      <div className="grid-2">
        {/* FILE UPLOAD CARD */}
        <form className="card" onSubmit={(e) => void handleUploadSubmit(e)}>
          <h2 className="card-title">Upload Reference Audio</h2>
          <p className="page-subtitle" style={{ margin: 0 }}>
            Accepts WAV, MP3, M4A, or FLAC (max 50 MB / 8 min). Server validates magic bytes and normalizes to 48 kHz WAV.
          </p>

          <label className="field">
            <span className="field-label">Seed Title</span>
            <input
              type="text"
              className="input"
              placeholder="Acoustic Guitar Hook"
              value={uploadTitle}
              onChange={(e) => setUploadTitle(e.target.value)}
            />
          </label>

          <label className="field">
            <span className="field-label">Audio File</span>
            <input
              type="file"
              className="input"
              accept=".wav,.mp3,.m4a,.flac,audio/*"
              disabled={!user.quota.can_use_covers}
              onChange={(e) => setSelectedFile(e.target.files?.[0] || null)}
            />
          </label>

          <button
            type="submit"
            className="btn btn-primary"
            disabled={!selectedFile || uploading || !user.quota.can_use_covers}
          >
            <Upload size={15} />
            <span>{uploading ? 'Uploading & Normalizing...' : 'Upload Audio Seed'}</span>
          </button>
        </form>

        {/* LIVE MIC RECORDER CARD */}
        <section className="card" aria-label="Microphone recorder">
          <div className="card-header">
            <h2 className="card-title">In-Browser Mic Recorder</h2>
            <span className={`badge${recording ? ' badge-accent' : ''}`}>
              {recording ? `REC · ${formatTimecode(elapsedSec)}` : 'Standby'}
            </span>
          </div>

          <label className="field">
            <span className="field-label">Input Device</span>
            <select
              className="select"
              aria-label="Microphone input device"
              value={selectedMicId}
              disabled={recording}
              onChange={(e) => setSelectedMicId(e.target.value)}
            >
              <option value="">System Default Microphone</option>
              {inputs.map((d) => (
                <option key={d.deviceId} value={d.deviceId}>
                  {d.label}
                </option>
              ))}
            </select>
          </label>

          <div className="field">
            <span className="field-label">
              Input Level (RMS) <span className="mono">{Math.round(rmsLevel * 100)}%</span>
            </span>
            <div className="meter-track" role="progressbar" aria-valuenow={Math.round(rmsLevel * 100)} aria-valuemin={0} aria-valuemax={100}>
              <div
                className={`meter-fill${rmsLevel > 0.8 ? ' is-hot' : ''}`}
                style={{ width: `${Math.round(rmsLevel * 100)}%` }}
              />
            </div>
          </div>

          <div style={{ display: 'flex', gap: 8 }}>
            {!recording ? (
              <button
                type="button"
                className="btn btn-primary"
                disabled={!user.quota.can_use_covers}
                onClick={() => void handleStartRecording()}
              >
                <Mic size={15} />
                <span>Start Recording</span>
              </button>
            ) : (
              <button type="button" className="btn btn-danger" onClick={() => void handleStopRecording()}>
                <Square size={14} />
                <span>Stop Recording</span>
              </button>
            )}
          </div>

          {captured && capturedPreviewUrl && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, paddingTop: 8, borderTop: '1px solid var(--border)' }}>
              <audio controls src={capturedPreviewUrl} style={{ width: '100%' }} />
              <div style={{ display: 'flex', gap: 8 }}>
                <input
                  type="text"
                  className="input"
                  value={micTitle}
                  onChange={(e) => setMicTitle(e.target.value)}
                  placeholder="Recording title"
                />
                <button
                  type="button"
                  className="btn btn-slate"
                  disabled={uploading}
                  onClick={() => void handleUploadRecording()}
                >
                  <Upload size={14} />
                  <span>Save Seed</span>
                </button>
              </div>
            </div>
          )}
        </section>
      </div>

      {/* SAVED AUDIO SEEDS LIST */}
      <section className="card">
        <div className="card-header">
          <h2 className="card-title">Saved Audio Seeds ({seeds.length})</h2>
        </div>

        {seeds.length === 0 ? (
          <div className="banner">No audio seeds uploaded yet.</div>
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Title</th>
                  <th>Source</th>
                  <th>Duration</th>
                  <th>Size</th>
                  <th>Created</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {seeds.map((seed) => (
                  <React.Fragment key={seed.id}>
                    <tr>
                      <td style={{ fontWeight: 600 }}>{seed.title}</td>
                      <td>
                        <span className="badge">{seed.source_type}</span>
                      </td>
                      <td className="mono">{formatTimecode(seed.duration_sec)}</td>
                      <td className="mono">{formatBytes(seed.size_bytes)}</td>
                      <td style={{ color: 'var(--fg-muted)', fontSize: 12.5 }}>
                        {formatDateTime(seed.created_at)}
                      </td>
                      <td>
                        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => setPreviewSeedId((prev) => (prev === seed.id ? null : seed.id))}
                          >
                            <Play size={13} />
                            <span>Preview</span>
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-slate"
                            onClick={() => onUseSeedForCover(seed.id)}
                          >
                            <Sparkles size={13} />
                            <span>Use as Cover Seed</span>
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-danger"
                            aria-label={`Delete seed ${seed.title}`}
                            onClick={() => setDeleteTarget(seed)}
                          >
                            <Trash2 size={13} />
                          </button>
                        </div>
                      </td>
                    </tr>
                    {previewSeedId === seed.id && (
                      <tr>
                        <td colSpan={6}>
                          <audio controls src={api.seeds.audioUrl(seed.id)} style={{ width: '100%' }} />
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* PHASE 3 READY PLACEHOLDER */}
      <section className="card">
        <div className="card-header">
          <h2 className="card-title">Personas &amp; Voice Profiles</h2>
          <span className="badge badge-slate">Phase 3 Roadmap</span>
        </div>
        <p className="page-subtitle" style={{ margin: 0 }}>
          Schema-ready slot for A100 LoRA voice profiles and reusable vocal personas. Reference audio seeds saved above remain compatible with upcoming Phase 3 adapters.
        </p>
      </section>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title="Delete Audio Seed?"
        confirmLabel="Delete Seed"
        confirmTone="danger"
        busy={deleting}
        onConfirm={handleConfirmDelete}
        onClose={() => setDeleteTarget(null)}
      >
        <p style={{ margin: 0, color: 'var(--fg-muted)' }}>
          Remove <strong>{deleteTarget?.title}</strong> from storage? Active queued cover jobs referencing this seed will block deletion cleanly.
        </p>
      </ConfirmDialog>
    </div>
  );
};
