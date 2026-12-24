/** Browser-agnostic Audio Output & Input Device Picker (supports setSinkId + Safari OS fallback + hot-plug). */

import React, { useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import {
  type AudioDeviceInfo,
  SAFARI_OUTPUT_FALLBACK_NOTICE,
  enumerateAudioDevices,
  subscribeDeviceChanges,
} from '../audio/engine';

export interface AudioDeviceMenuProps {
  selectedOutputId: string;
  onSelectOutput: (deviceId: string) => void;
  onClose: () => void;
}

export const AudioDeviceMenu: React.FC<AudioDeviceMenuProps> = ({
  selectedOutputId,
  onSelectOutput,
  onClose,
}) => {
  const [outputs, setOutputs] = useState<AudioDeviceInfo[]>([]);
  const [inputs, setInputs] = useState<AudioDeviceInfo[]>([]);
  const [supportsOutputSelect, setSupportsOutputSelect] = useState(false);

  const loadDevices = async () => {
    const res = await enumerateAudioDevices();
    setOutputs(res.outputs);
    setInputs(res.inputs);
    setSupportsOutputSelect(res.supportsOutputSelect);
  };

  useEffect(() => {
    void loadDevices();
    return subscribeDeviceChanges(() => {
      void loadDevices();
    });
  }, []);

  return (
    <div className="device-popover" aria-label="Audio devices">
      <div className="take-row">
        <strong style={{ fontSize: 13 }}>Audio Hardware</strong>
        <div style={{ display: 'flex', gap: 6 }}>
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            onClick={() => void loadDevices()}
            aria-label="Refresh audio devices"
          >
            <RefreshCw size={13} />
          </button>
          <button type="button" className="btn btn-sm" onClick={onClose}>
            Done
          </button>
        </div>
      </div>

      <div className="field">
        <span className="field-label">Playback Output</span>
        {supportsOutputSelect ? (
          <select
            className="select"
            aria-label="Playback output device"
            value={selectedOutputId}
            onChange={(e) => onSelectOutput(e.target.value)}
          >
            <option value="">System Default Output</option>
            {outputs.map((d) => (
              <option key={d.deviceId} value={d.deviceId}>
                {d.label}
              </option>
            ))}
          </select>
        ) : (
          <div className="banner" style={{ fontSize: 12, padding: '8px 10px' }}>
            {SAFARI_OUTPUT_FALLBACK_NOTICE}
          </div>
        )}
      </div>

      <div className="field">
        <span className="field-label">Detected Microphones ({inputs.length})</span>
        <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
          {inputs.length > 0
            ? inputs.map((d) => d.label).join(' · ')
            : 'Open Seeds & Voices to grant microphone access and select an input.'}
        </div>
      </div>
    </div>
  );
};
