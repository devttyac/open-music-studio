import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import {
  MIN_SELECTION_SECONDS,
  WaveformCanvas,
  clampSelectionBounds,
} from '../components/WaveformCanvas';

describe('WaveformCanvas selection bounds', () => {
  it('enforces minimum 2.0s selection window within [0, duration]', () => {
    const narrowEnd = clampSelectionBounds(10, 10.5, 60, 'end');
    expect(narrowEnd.endSec - narrowEnd.startSec).toBeGreaterThanOrEqual(MIN_SELECTION_SECONDS);
    expect(narrowEnd).toEqual({ startSec: 8.5, endSec: 10.5 });

    const narrowStart = clampSelectionBounds(59.5, 60, 60, 'start');
    expect(narrowStart).toEqual({ startSec: 58, endSec: 60 });

    const outOfBounds = clampSelectionBounds(-5, 999, 45, 'end');
    expect(outOfBounds).toEqual({ startSec: 0, endSec: 45 });
  });

  it('emits clamped bounds when numeric inputs are edited', () => {
    const onSelectionChange = vi.fn();
    render(
      <WaveformCanvas
        peaks={[
          [-0.2, 0.2],
          [-0.5, 0.5],
          [-0.3, 0.3],
        ]}
        durationSec={30}
        currentTimeSec={5}
        selectionStartSec={10}
        selectionEndSec={15}
        onSeek={vi.fn()}
        onSelectionChange={onSelectionChange}
      />,
    );

    const endInput = screen.getByLabelText('Replace section end seconds');
    fireEvent.change(endInput, { target: { value: '11' } });
    expect(onSelectionChange).toHaveBeenCalledWith(9, 11);
  });
});
