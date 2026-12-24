import { describe, expect, it } from 'vitest';
import {
  SAFARI_OUTPUT_FALLBACK_NOTICE,
  applyAudioOutputSink,
  computeEffectiveStemGain,
  defaultStemMixState,
  encodePcm16Wav,
  negotiateRecorderMimeType,
} from '../audio/engine';

describe('Audio engine MIME negotiation, Safari fallback & stem mixer helpers', () => {
  it('prefers audio/webm;codecs=opus on Chromium and falls back to audio/mp4 on Safari', () => {
    const chromium = negotiateRecorderMimeType((m) => m === 'audio/webm;codecs=opus');
    expect(chromium).toEqual({ mimeType: 'audio/webm;codecs=opus', extension: 'webm' });

    const safari = negotiateRecorderMimeType((m) => m === 'audio/mp4');
    expect(safari).toEqual({ mimeType: 'audio/mp4', extension: 'm4a' });
  });

  it('returns Safari system output fallback notice when setSinkId is unsupported', async () => {
    const audioEl = document.createElement('audio');
    const result = await applyAudioOutputSink(audioEl, 'usb-dac-1');
    expect(result.applied).toBe(false);
    expect(result.fallbackNotice).toBe(SAFARI_OUTPUT_FALLBACK_NOTICE);
  });

  it('computes stem mute and solo gains accurately', () => {
    const mix = defaultStemMixState();
    mix.vocals.solo = true;
    mix.vocals.volume = 1.25;
    mix.drums.volume = 0.8;

    expect(computeEffectiveStemGain(mix, 'vocals')).toBe(1.25);
    expect(computeEffectiveStemGain(mix, 'drums')).toBe(0);

    mix.vocals.muted = true;
    expect(computeEffectiveStemGain(mix, 'vocals')).toBe(0);
  });

  it('encodes a valid RIFF/WAVE 16-bit PCM Blob', async () => {
    const fakeBuffer = {
      numberOfChannels: 2,
      sampleRate: 48000,
      length: 100,
      getChannelData: () => new Float32Array(100).fill(0.25),
    } as unknown as AudioBuffer;

    const blob = encodePcm16Wav(fakeBuffer);
    expect(blob.type).toBe('audio/wav');
    expect(blob.size).toBe(44 + 100 * 2 * 2);

    const rawBuf = await new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.onerror = () => reject(reader.error);
      reader.readAsArrayBuffer(blob);
    });
    const bytes = new Uint8Array(rawBuf);
    const header = String.fromCharCode(...bytes.slice(0, 4), ...bytes.slice(8, 12));
    expect(header).toBe('RIFFWAVE');
  });
});
