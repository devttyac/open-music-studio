/**
 * Browser-agnostic Web Audio Engine for Open Music Studio (Chromium + Safari / WebKit).
 * - Single shared AudioContext unlocked strictly on user gesture (Safari-safe)
 * - Output device switching via setSinkId() with explicit Safari OS fallback notice
 * - Synchronized 4-stem Web Audio mixer with GainNode, Mute, Solo, seek & OfflineAudioContext WAV bounce
 * - Microphone recorder with automatic MIME negotiation + live AnalyserNode RMS input level meter
 */

import type { StemMixState, StemName } from '../types/api';

export const STEM_NAMES: readonly StemName[] = ['vocals', 'drums', 'bass', 'other'] as const;

export const SAFARI_OUTPUT_FALLBACK_NOTICE =
  'Output device managed by macOS/iOS System Sound';

export function defaultStemMixState(): StemMixState {
  return {
    vocals: { volume: 1.0, muted: false, solo: false },
    drums: { volume: 1.0, muted: false, solo: false },
    bass: { volume: 1.0, muted: false, solo: false },
    other: { volume: 1.0, muted: false, solo: false },
  };
}

// ---------------------------------------------------------------------------
// Single Shared Safari-Safe AudioContext
// ---------------------------------------------------------------------------

let sharedAudioCtx: AudioContext | null = null;

export function getOrUnlockAudioContext(): AudioContext {
  if (!sharedAudioCtx) {
    const AudioCtx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) {
      throw new Error('Web Audio API is not supported in this browser');
    }
    sharedAudioCtx = new AudioCtx();
  }
  if (sharedAudioCtx.state === 'suspended') {
    void sharedAudioCtx.resume();
  }
  return sharedAudioCtx;
}

// ---------------------------------------------------------------------------
// Audio Output & Input Device Management (NFR-09, NFR-10)
// ---------------------------------------------------------------------------

export interface AudioDeviceInfo {
  deviceId: string;
  label: string;
  kind: 'audioinput' | 'audiooutput';
}

export function supportsSetSinkId(mediaEl?: HTMLMediaElement | null): boolean {
  if (mediaEl) {
    return typeof (mediaEl as HTMLMediaElement & { setSinkId?: unknown }).setSinkId === 'function';
  }
  if (typeof HTMLMediaElement === 'undefined') return false;
  return 'setSinkId' in HTMLMediaElement.prototype;
}

export async function applyAudioOutputSink(
  mediaEl: HTMLMediaElement | null,
  deviceId: string,
): Promise<{ applied: boolean; fallbackNotice: string | null }> {
  if (!mediaEl || !supportsSetSinkId(mediaEl)) {
    return { applied: false, fallbackNotice: SAFARI_OUTPUT_FALLBACK_NOTICE };
  }
  const elWithSink = mediaEl as HTMLMediaElement & { setSinkId: (id: string) => Promise<void> };
  await elWithSink.setSinkId(deviceId);
  return { applied: true, fallbackNotice: null };
}

export async function enumerateAudioDevices(): Promise<{
  inputs: AudioDeviceInfo[];
  outputs: AudioDeviceInfo[];
  supportsOutputSelect: boolean;
}> {
  const supportsOutputSelect = supportsSetSinkId();
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.enumerateDevices) {
    return { inputs: [], outputs: [], supportsOutputSelect };
  }
  const devices = await navigator.mediaDevices.enumerateDevices();
  const inputs: AudioDeviceInfo[] = [];
  const outputs: AudioDeviceInfo[] = [];

  let inIdx = 1;
  let outIdx = 1;
  for (const d of devices) {
    if (d.kind === 'audioinput') {
      inputs.push({
        deviceId: d.deviceId,
        label: d.label || `Microphone ${inIdx++}`,
        kind: 'audioinput',
      });
    } else if (d.kind === 'audiooutput') {
      outputs.push({
        deviceId: d.deviceId,
        label: d.label || `Audio Output ${outIdx++}`,
        kind: 'audiooutput',
      });
    }
  }
  return { inputs, outputs, supportsOutputSelect };
}

export function subscribeDeviceChanges(onChange: () => void): () => void {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.addEventListener) {
    return () => undefined;
  }
  navigator.mediaDevices.addEventListener('devicechange', onChange);
  return () => {
    navigator.mediaDevices.removeEventListener('devicechange', onChange);
  };
}

// ---------------------------------------------------------------------------
// Recorder MIME Matrix (Safari audio/mp4 vs Chromium audio/webm)
// ---------------------------------------------------------------------------

export const RECORDER_MIME_CANDIDATES = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/mp4;codecs=mp4a.40.2',
  'audio/mp4',
  'audio/ogg;codecs=opus',
] as const;

export function negotiateRecorderMimeType(
  isSupportedFn?: (mime: string) => boolean,
): { mimeType: string; extension: string } {
  const checker =
    isSupportedFn ||
    (typeof MediaRecorder !== 'undefined' && typeof MediaRecorder.isTypeSupported === 'function'
      ? (m: string) => MediaRecorder.isTypeSupported(m)
      : () => false);

  for (const candidate of RECORDER_MIME_CANDIDATES) {
    if (checker(candidate)) {
      const extension = candidate.includes('mp4')
        ? 'm4a'
        : candidate.includes('ogg')
          ? 'ogg'
          : 'webm';
      return { mimeType: candidate, extension };
    }
  }
  return { mimeType: '', extension: 'webm' };
}

// ---------------------------------------------------------------------------
// Live Microphone Recorder with AnalyserNode RMS Input Meter
// ---------------------------------------------------------------------------

export interface MicRecordingResult {
  blob: Blob;
  mimeType: string;
  extension: string;
  durationSec: number;
}

export class MicRecorderSession {
  private stream: MediaStream | null = null;
  private recorder: MediaRecorder | null = null;
  private chunks: Blob[] = [];
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private analyser: AnalyserNode | null = null;
  private rafId: number | null = null;
  private startedAtMs = 0;
  private chosenMime = '';
  private chosenExt = 'webm';

  async start(options: {
    deviceId?: string;
    onLevel?: (rms: number) => void;
    onElapsed?: (sec: number) => void;
  }): Promise<void> {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('Microphone recording is not supported in this browser');
    }

    const audioConstraint: MediaTrackConstraints | boolean = options.deviceId
      ? { deviceId: { exact: options.deviceId } }
      : true;

    this.stream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraint });
    const ctx = getOrUnlockAudioContext();
    this.sourceNode = ctx.createMediaStreamSource(this.stream);
    this.analyser = ctx.createAnalyser();
    this.analyser.fftSize = 512;
    this.sourceNode.connect(this.analyser);

    const { mimeType, extension } = negotiateRecorderMimeType();
    this.chosenMime = mimeType;
    this.chosenExt = extension;
    this.chunks = [];

    const recorderOptions: MediaRecorderOptions = mimeType ? { mimeType } : {};
    this.recorder = new MediaRecorder(this.stream, recorderOptions);
    this.recorder.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) {
        this.chunks.push(ev.data);
      }
    };

    this.startedAtMs = performance.now();
    this.recorder.start(250);

    const dataBuf = new Uint8Array(this.analyser.fftSize);
    const tick = () => {
      if (!this.analyser) return;
      this.analyser.getByteTimeDomainData(dataBuf);
      let sumSq = 0;
      for (let i = 0; i < dataBuf.length; i += 1) {
        const norm = (dataBuf[i] - 128) / 128;
        sumSq += norm * norm;
      }
      const rms = Math.min(1, Math.sqrt(sumSq / dataBuf.length) * 2.2);
      options.onLevel?.(rms);
      options.onElapsed?.((performance.now() - this.startedAtMs) / 1000);
      this.rafId = window.requestAnimationFrame(tick);
    };
    this.rafId = window.requestAnimationFrame(tick);
  }

  stop(): Promise<MicRecordingResult> {
    return new Promise((resolve, reject) => {
      const rec = this.recorder;
      if (!rec) {
        reject(new Error('Recorder is not active'));
        return;
      }

      const cleanup = () => {
        if (this.rafId !== null) {
          window.cancelAnimationFrame(this.rafId);
          this.rafId = null;
        }
        this.sourceNode?.disconnect();
        this.analyser?.disconnect();
        this.sourceNode = null;
        this.analyser = null;
        this.stream?.getTracks().forEach((t) => t.stop());
        this.stream = null;
        this.recorder = null;
      };

      rec.onstop = () => {
        const durationSec = Math.max(0.1, (performance.now() - this.startedAtMs) / 1000);
        const mimeType = this.chosenMime || rec.mimeType || 'audio/webm';
        const blob = new Blob(this.chunks, { type: mimeType });
        cleanup();
        resolve({ blob, mimeType, extension: this.chosenExt, durationSec });
      };

      rec.onerror = () => {
        cleanup();
        reject(new Error('Microphone recording failed'));
      };

      if (rec.state !== 'inactive') {
        rec.stop();
      } else {
        cleanup();
        reject(new Error('Recorder already stopped'));
      }
    });
  }

  abort(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
    try {
      if (this.recorder && this.recorder.state !== 'inactive') {
        this.recorder.stop();
      }
    } catch {
      // Ignore abort cleanup errors
    }
    this.sourceNode?.disconnect();
    this.analyser?.disconnect();
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    this.recorder = null;
  }
}

// ---------------------------------------------------------------------------
// Effective Gain Calculation & 16-bit PCM WAV Encoder
// ---------------------------------------------------------------------------

export function computeEffectiveStemGain(mix: StemMixState, stem: StemName): number {
  const anySolo = STEM_NAMES.some((name) => mix[name].solo);
  const channel = mix[stem];
  if (channel.muted) return 0;
  if (anySolo && !channel.solo) return 0;
  return Math.max(0, Math.min(1.5, channel.volume));
}

export function encodePcm16Wav(buffer: AudioBuffer): Blob {
  const numChannels = Math.min(2, buffer.numberOfChannels);
  const sampleRate = buffer.sampleRate;
  const numFrames = buffer.length;
  const bytesPerSample = 2;
  const blockAlign = numChannels * bytesPerSample;
  const dataSize = numFrames * blockAlign;
  const arrayBuffer = new ArrayBuffer(44 + dataSize);
  const view = new DataView(arrayBuffer);

  const writeStr = (offset: number, text: string) => {
    for (let i = 0; i < text.length; i += 1) {
      view.setUint8(offset + i, text.charCodeAt(i));
    }
  };

  writeStr(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeStr(8, 'WAVE');
  writeStr(12, 'fmt ');
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * blockAlign, true);
  view.setUint16(32, blockAlign, true);
  view.setUint16(34, 16, true); // 16-bit
  writeStr(36, 'data');
  view.setUint32(40, dataSize, true);

  const channels: Float32Array[] = [];
  for (let ch = 0; ch < numChannels; ch += 1) {
    channels.push(buffer.getChannelData(ch));
  }

  let offset = 44;
  for (let i = 0; i < numFrames; i += 1) {
    for (let ch = 0; ch < numChannels; ch += 1) {
      const sample = Math.max(-1, Math.min(1, channels[ch][i] || 0));
      view.setInt16(offset, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
      offset += 2;
    }
  }

  return new Blob([arrayBuffer], { type: 'audio/wav' });
}

// ---------------------------------------------------------------------------
// Synchronized 4-Stem Web Audio Mixer + Offline Bounce Master WAV
// ---------------------------------------------------------------------------

export class StemMixerEngine {
  private buffers: Partial<Record<StemName, AudioBuffer>> = {};
  private sources: Partial<Record<StemName, AudioBufferSourceNode>> = {};
  private gains: Partial<Record<StemName, GainNode>> = {};
  private mixState: StemMixState = defaultStemMixState();
  private playing = false;
  private startedAtCtxTime = 0;
  private offsetSec = 0;
  private durationSec = 0;

  async loadStems(urls: Record<StemName, string>): Promise<number> {
    this.stop();
    const ctx = getOrUnlockAudioContext();
    const loaded: Partial<Record<StemName, AudioBuffer>> = {};
    let maxDur = 0;

    await Promise.all(
      STEM_NAMES.map(async (name) => {
        const res = await fetch(urls[name], { credentials: 'include' });
        if (!res.ok) {
          throw new Error(`Failed to fetch ${name} stem (${res.status})`);
        }
        const raw = await res.arrayBuffer();
        const decoded = await ctx.decodeAudioData(raw.slice(0));
        loaded[name] = decoded;
        if (decoded.duration > maxDur) {
          maxDur = decoded.duration;
        }
      }),
    );

    this.buffers = loaded;
    this.durationSec = maxDur;
    this.offsetSec = 0;
    return maxDur;
  }

  isLoaded(): boolean {
    return STEM_NAMES.every((name) => Boolean(this.buffers[name]));
  }

  getDuration(): number {
    return this.durationSec;
  }

  isPlaying(): boolean {
    return this.playing;
  }

  getCurrentTime(): number {
    if (!this.playing || !sharedAudioCtx) return this.offsetSec;
    const elapsed = Math.max(0, sharedAudioCtx.currentTime - this.startedAtCtxTime);
    return Math.min(this.durationSec, this.offsetSec + elapsed);
  }

  setMixState(next: StemMixState): void {
    this.mixState = next;
    const ctx = sharedAudioCtx;
    for (const name of STEM_NAMES) {
      const gainNode = this.gains[name];
      if (gainNode && ctx) {
        gainNode.gain.setTargetAtTime(computeEffectiveStemGain(next, name), ctx.currentTime, 0.015);
      }
    }
  }

  play(fromSec?: number): void {
    if (!this.isLoaded()) return;
    const ctx = getOrUnlockAudioContext();
    this.teardownNodes();

    const startOffset = Math.max(0, Math.min(this.durationSec, fromSec ?? this.offsetSec));
    const scheduleAt = ctx.currentTime + 0.04;

    for (const name of STEM_NAMES) {
      const buf = this.buffers[name];
      if (!buf) continue;
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const gain = ctx.createGain();
      gain.gain.value = computeEffectiveStemGain(this.mixState, name);
      src.connect(gain);
      gain.connect(ctx.destination);
      src.start(scheduleAt, startOffset);
      this.sources[name] = src;
      this.gains[name] = gain;
    }

    this.offsetSec = startOffset;
    this.startedAtCtxTime = scheduleAt;
    this.playing = true;
  }

  pause(): number {
    if (!this.playing) return this.offsetSec;
    const pos = this.getCurrentTime();
    this.teardownNodes();
    this.offsetSec = pos;
    this.playing = false;
    return pos;
  }

  seek(sec: number): void {
    const clamped = Math.max(0, Math.min(this.durationSec, sec));
    if (this.playing) {
      this.play(clamped);
    } else {
      this.offsetSec = clamped;
    }
  }

  stop(): void {
    this.teardownNodes();
    this.offsetSec = 0;
    this.playing = false;
  }

  async bounceMasterWav(): Promise<Blob> {
    if (!this.isLoaded()) {
      throw new Error('Load stems first before bouncing master WAV');
    }
    const sampleBuf = this.buffers.vocals!;
    const sampleRate = sampleBuf.sampleRate || 48000;
    const length = Math.max(1, Math.ceil(this.durationSec * sampleRate));
    const offline = new OfflineAudioContext(2, length, sampleRate);

    for (const name of STEM_NAMES) {
      const buf = this.buffers[name];
      if (!buf) continue;
      const src = offline.createBufferSource();
      src.buffer = buf;
      const gain = offline.createGain();
      gain.gain.value = computeEffectiveStemGain(this.mixState, name);
      src.connect(gain);
      gain.connect(offline.destination);
      src.start(0);
    }

    const rendered = await offline.startRendering();
    return encodePcm16Wav(rendered);
  }

  private teardownNodes(): void {
    for (const name of STEM_NAMES) {
      const src = this.sources[name];
      if (src) {
        try {
          src.stop();
        } catch {
          // Node may already be stopped
        }
        src.disconnect();
      }
      this.gains[name]?.disconnect();
    }
    this.sources = {};
    this.gains = {};
  }
}
