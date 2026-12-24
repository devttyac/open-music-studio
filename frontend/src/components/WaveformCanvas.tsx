/**
 * Interactive 256-bin WaveformCanvas with playhead scrubbing and draggable/numeric
 * Replace Section [start_sec - end_sec] brackets enforcing `end - start >= 2.0 s` within `[0, duration]`.
 */

import React, { useEffect, useRef, useState } from 'react';
import { formatTimecode } from '../utils/format';

export const MIN_SELECTION_SECONDS = 2.0;

export function clampSelectionBounds(
  startSec: number,
  endSec: number,
  durationSec: number,
  changedEdge: 'start' | 'end' = 'end',
): { startSec: number; endSec: number } {
  const safeDur = Math.max(MIN_SELECTION_SECONDS, Number.isFinite(durationSec) ? durationSec : MIN_SELECTION_SECONDS);
  let s = Math.max(0, Math.min(safeDur, Number.isFinite(startSec) ? startSec : 0));
  let e = Math.max(0, Math.min(safeDur, Number.isFinite(endSec) ? endSec : safeDur));

  if (e - s < MIN_SELECTION_SECONDS) {
    if (changedEdge === 'start') {
      s = Math.max(0, Math.min(s, safeDur - MIN_SELECTION_SECONDS));
      e = Math.min(safeDur, s + MIN_SELECTION_SECONDS);
    } else {
      e = Math.min(safeDur, Math.max(e, MIN_SELECTION_SECONDS));
      s = Math.max(0, e - MIN_SELECTION_SECONDS);
    }
  }

  return {
    startSec: Number(s.toFixed(2)),
    endSec: Number(e.toFixed(2)),
  };
}

export interface WaveformCanvasProps {
  peaks: [number, number][];
  durationSec: number;
  currentTimeSec: number;
  selectionStartSec: number;
  selectionEndSec: number;
  onSeek: (sec: number) => void;
  onSelectionChange: (startSec: number, endSec: number) => void;
}

export const WaveformCanvas: React.FC<WaveformCanvasProps> = ({
  peaks,
  durationSec,
  currentTimeSec,
  selectionStartSec,
  selectionEndSec,
  onSeek,
  onSelectionChange,
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [dragMode, setDragMode] = useState<'none' | 'start' | 'end' | 'seek'>('none');

  const effectiveDuration = Math.max(durationSec || 0, MIN_SELECTION_SECONDS);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const dpr = window.devicePixelRatio || 1;
    const width = canvas.clientWidth || 720;
    const height = canvas.clientHeight || 126;
    if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
    }

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);

    const styles = getComputedStyle(document.documentElement);
    const wavePlayed = styles.getPropertyValue('--wave-played').trim() || '#555';
    const waveUnplayed = styles.getPropertyValue('--wave-unplayed').trim() || '#bbb';
    const waveAxis = styles.getPropertyValue('--wave-axis').trim() || '#ccc';
    const accent = styles.getPropertyValue('--accent').trim() || '#c84217';
    const accentWindow = styles.getPropertyValue('--accent-window').trim() || 'rgba(200,66,23,0.14)';
    const accent2 = styles.getPropertyValue('--accent-2').trim() || '#1e6b73';

    const midY = height / 2;

    // Selection window shading
    const selStartX = (selectionStartSec / effectiveDuration) * width;
    const selEndX = (selectionEndSec / effectiveDuration) * width;
    ctx.fillStyle = accentWindow;
    ctx.fillRect(selStartX, 0, Math.max(2, selEndX - selStartX), height);

    // Center axis line
    ctx.strokeStyle = waveAxis;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, midY);
    ctx.lineTo(width, midY);
    ctx.stroke();

    // Waveform bars
    const bins = peaks.length > 0 ? peaks : Array.from({ length: 128 }, () => [-0.15, 0.15] as [number, number]);
    const barStep = width / bins.length;
    const barW = Math.max(1.5, barStep * 0.68);
    const playX = (Math.min(currentTimeSec, effectiveDuration) / effectiveDuration) * width;

    for (let i = 0; i < bins.length; i += 1) {
      const [minV, maxV] = bins[i];
      const x = i * barStep;
      const topH = Math.max(2, Math.abs(maxV) * (midY - 8));
      const botH = Math.max(2, Math.abs(minV) * (midY - 8));
      const inSelection = x >= selStartX && x <= selEndX;
      ctx.fillStyle = inSelection ? accent : x <= playX ? wavePlayed : waveUnplayed;
      ctx.fillRect(x, midY - topH, barW, topH + botH);
    }

    // Replace Section brackets
    ctx.strokeStyle = accent;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(selStartX, 0);
    ctx.lineTo(selStartX, height);
    ctx.moveTo(selEndX, 0);
    ctx.lineTo(selEndX, height);
    ctx.stroke();

    // Bracket handles
    ctx.fillStyle = accent;
    ctx.fillRect(selStartX - 4, 0, 8, 12);
    ctx.fillRect(selEndX - 4, 0, 8, 12);

    // Playhead
    ctx.strokeStyle = accent2;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(playX, 0);
    ctx.lineTo(playX, height);
    ctx.stroke();

    ctx.restore();
  }, [peaks, effectiveDuration, currentTimeSec, selectionStartSec, selectionEndSec]);

  const secFromPointer = (clientX: number): number => {
    const canvas = canvasRef.current;
    if (!canvas) return 0;
    const rect = canvas.getBoundingClientRect();
    const ratio = rect.width > 0 ? Math.max(0, Math.min(1, (clientX - rect.left) / rect.width)) : 0;
    return ratio * effectiveDuration;
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const sec = secFromPointer(e.clientX);
    const toleranceSec = Math.max(0.8, effectiveDuration * 0.025);
    if (Math.abs(sec - selectionStartSec) <= toleranceSec) {
      setDragMode('start');
    } else if (Math.abs(sec - selectionEndSec) <= toleranceSec) {
      setDragMode('end');
    } else {
      setDragMode('seek');
      onSeek(sec);
    }
    e.currentTarget.setPointerCapture?.(e.pointerId);
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (dragMode === 'none') return;
    const sec = secFromPointer(e.clientX);
    if (dragMode === 'seek') {
      onSeek(sec);
    } else if (dragMode === 'start') {
      const next = clampSelectionBounds(sec, selectionEndSec, effectiveDuration, 'start');
      onSelectionChange(next.startSec, next.endSec);
    } else if (dragMode === 'end') {
      const next = clampSelectionBounds(selectionStartSec, sec, effectiveDuration, 'end');
      onSelectionChange(next.startSec, next.endSec);
    }
  };

  const handlePointerUp = () => {
    setDragMode('none');
  };

  const handleNumericStart = (raw: string) => {
    const val = Number(raw);
    const next = clampSelectionBounds(val, selectionEndSec, effectiveDuration, 'start');
    onSelectionChange(next.startSec, next.endSec);
  };

  const handleNumericEnd = (raw: string) => {
    const val = Number(raw);
    const next = clampSelectionBounds(selectionStartSec, val, effectiveDuration, 'end');
    onSelectionChange(next.startSec, next.endSec);
  };

  return (
    <div className="waveform-wrap">
      <div className="take-row">
        <span className="badge badge-accent">
          Replace Section [{formatTimecode(selectionStartSec)} – {formatTimecode(selectionEndSec)}]
        </span>
        <span className="mono" style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
          Playhead {formatTimecode(currentTimeSec)} / {formatTimecode(effectiveDuration)}
        </span>
      </div>

      <canvas
        ref={canvasRef}
        className="waveform-canvas"
        aria-label="Track waveform editor"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
      />

      <div className="grid-2" style={{ gap: 10 }}>
        <label className="field">
          <span className="field-label">
            Replace Start (sec) <span className="mono">{formatTimecode(selectionStartSec)}</span>
          </span>
          <input
            type="number"
            className="input mono"
            aria-label="Replace section start seconds"
            min={0}
            max={Math.max(0, effectiveDuration - MIN_SELECTION_SECONDS)}
            step={0.5}
            value={selectionStartSec}
            onChange={(e) => handleNumericStart(e.target.value)}
          />
        </label>

        <label className="field">
          <span className="field-label">
            Replace End (sec) <span className="mono">{formatTimecode(selectionEndSec)}</span>
          </span>
          <input
            type="number"
            className="input mono"
            aria-label="Replace section end seconds"
            min={MIN_SELECTION_SECONDS}
            max={effectiveDuration}
            step={0.5}
            value={selectionEndSec}
            onChange={(e) => handleNumericEnd(e.target.value)}
          />
        </label>
      </div>
    </div>
  );
};
