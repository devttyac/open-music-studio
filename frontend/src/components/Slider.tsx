/** Native `<input type="range">` slider with JS-synced `--slider-progress` CSS custom property (Safari-safe). */

import React from 'react';

export interface SliderProps {
  value: number;
  min: number;
  max: number;
  step?: number;
  onChange: (nextValue: number) => void;
  ariaLabel: string;
  tone?: 'accent' | 'slate';
  disabled?: boolean;
  id?: string;
}

export const Slider: React.FC<SliderProps> = ({
  value,
  min,
  max,
  step = 0.01,
  onChange,
  ariaLabel,
  tone = 'accent',
  disabled = false,
  id,
}) => {
  const span = max - min;
  const pct = span > 0 ? Math.max(0, Math.min(100, ((value - min) / span) * 100)) : 0;

  return (
    <input
      id={id}
      type="range"
      className={`oms-slider${tone === 'slate' ? ' is-slate' : ''}`}
      min={min}
      max={max}
      step={step}
      value={Number.isFinite(value) ? value : min}
      disabled={disabled}
      aria-label={ariaLabel}
      style={{ '--slider-progress': `${pct.toFixed(2)}%` } as React.CSSProperties}
      onChange={(e) => onChange(Number(e.target.value))}
    />
  );
};
