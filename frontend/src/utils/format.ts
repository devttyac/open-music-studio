/** Formatting and error-extraction helpers (zero PII / safe defaults). */

export function formatTimecode(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '0:00';
  const total = Math.floor(seconds);
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${mins}:${secs.toString().padStart(2, '0')}`;
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb.toFixed(1)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb.toFixed(2)} MB`;
  return `${(mb / 1024).toFixed(2)} GB`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function extractErrorMessage(err: unknown, fallback = 'Request failed'): string {
  if (err instanceof Error && err.message) return err.message;
  if (typeof err === 'string' && err.trim()) return err;
  return fallback;
}

export function slugifyHeading(text: string): string {
  const cleaned = text
    .toLowerCase()
    .replace(/[^a-z0-9\s-]/g, '')
    .trim()
    .replace(/[\s-]+/g, '-');
  return cleaned || 'section';
}

export function formatEngineProvenance(engineId: string | null | undefined): string {
  const id = (engineId || '').trim();
  const lower = id.toLowerCase();
  if (lower === 'oms-dsp-vocal-tune') {
    return 'DSP · Vocal Tune';
  }
  if (lower === 'oms-dsp-reverse') {
    return 'DSP · Reverse Audio';
  }
  if (lower.startsWith('oms-dsp-')) {
    return `DSP · ${id}`;
  }
  if (!id || lower === 'ace-step-1.5') {
    return 'AI · ACE-Step 1.5';
  }
  return `AI · ${id}`;
}
