import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import {
  ActionPalette,
  PINNED_ACTIONS_STORAGE_KEY,
  loadPinnedActionIds,
  savePinnedActionIds,
} from '../components/ActionPalette';
import type { TrackOut } from '../types/api';

const sampleTrack: TrackOut = {
  id: '00000000-0000-0000-0000-000000000001',
  owner_user_id: '00000000-0000-0000-0000-000000000009',
  workspace_id: '00000000-0000-0000-0000-000000000002',
  job_id: '00000000-0000-0000-0000-000000000003',
  parent_track_id: null,
  parent_seed_id: null,
  operation: 'text2music',
  status: 'ready',
  title: 'Test Track',
  lyrics: null,
  style_prompt: 'acoustic',
  exclude_style: null,
  bpm: 120,
  duration_sec: 12,
  seed_value: 42,
  engine_id: 'ace-step-1.5',
  edit_region_json: null,
  size_bytes: 1024,
  is_starred: false,
  stem_mix_state_json: null,
  notes: null,
  created_at: '2026-12-24T00:00:00Z',
  updated_at: '2026-12-24T00:00:00Z',
};

describe('ActionPalette', () => {
  beforeEach(() => {
    const store = new Map<string, string>();
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      value: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => store.set(k, v),
        removeItem: (k: string) => store.delete(k),
        clear: () => store.clear(),
      },
    });
  });

  it('filters actions by slash query and dispatches via Enter', () => {
    const onClose = vi.fn();
    const onRunAction = vi.fn();
    const onTogglePin = vi.fn();

    render(
      <ActionPalette
        open
        activeTrack={sampleTrack}
        pinnedIds={['reverse', 'midi']}
        onClose={onClose}
        onRunAction={onRunAction}
        onTogglePin={onTogglePin}
      />,
    );

    const search = screen.getByLabelText('Search studio actions');
    fireEvent.change(search, { target: { value: '/midi' } });
    expect(screen.getByText('Audio to MIDI (.mid)')).toBeTruthy();
    expect(screen.queryByText('Reverse Audio')).toBeNull();

    fireEvent.keyDown(search, { key: 'Enter' });
    expect(onRunAction).toHaveBeenCalledWith('midi');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('supports ArrowDown navigation and Escape closing', () => {
    const onClose = vi.fn();
    const onRunAction = vi.fn();

    render(
      <ActionPalette
        open
        activeTrack={sampleTrack}
        pinnedIds={['reverse']}
        onClose={onClose}
        onRunAction={onRunAction}
        onTogglePin={vi.fn()}
      />,
    );

    const search = screen.getByLabelText('Search studio actions');
    fireEvent.keyDown(search, { key: 'ArrowDown' });
    fireEvent.keyDown(search, { key: 'Enter' });
    expect(onRunAction).toHaveBeenCalledWith('midi');

    fireEvent.keyDown(search, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it('disables track actions when no track is selected and toggles pin button', () => {
    const onRunAction = vi.fn();
    const onTogglePin = vi.fn();

    render(
      <ActionPalette
        open
        activeTrack={null}
        pinnedIds={['reverse']}
        onClose={vi.fn()}
        onRunAction={onRunAction}
        onTogglePin={onTogglePin}
      />,
    );

    const reverseOption = screen.getAllByRole('option')[0];
    expect(reverseOption.getAttribute('aria-disabled')).toBe('true');

    fireEvent.click(screen.getByLabelText('Unpin Reverse Audio'));
    expect(onTogglePin).toHaveBeenCalledWith('reverse');
    expect(onRunAction).not.toHaveBeenCalled();
  });

  it('validates pinned action IDs persisted in localStorage against allowlist', () => {
    window.localStorage.setItem(
      PINNED_ACTIONS_STORAGE_KEY,
      JSON.stringify(['reverse', 'evil_injected_action', 'midi', 'reverse', 123]),
    );
    expect(loadPinnedActionIds()).toEqual(['reverse', 'midi']);

    window.localStorage.setItem(PINNED_ACTIONS_STORAGE_KEY, '{not-json');
    expect(loadPinnedActionIds()).toEqual(['reverse', 'midi']);

    savePinnedActionIds(['stems', 'midi']);
    expect(loadPinnedActionIds()).toEqual(['stems', 'midi']);
  });

  it('filters /tune (Vocal Tune), dispatches on Enter, and disables when no track is selected', () => {
    const onClose = vi.fn();
    const onRunAction = vi.fn();
    const onTogglePin = vi.fn();

    const { rerender } = render(
      <ActionPalette
        open
        activeTrack={sampleTrack}
        pinnedIds={['reverse', 'midi']}
        onClose={onClose}
        onRunAction={onRunAction}
        onTogglePin={onTogglePin}
      />,
    );

    const search = screen.getByLabelText('Search studio actions');
    fireEvent.change(search, { target: { value: '/tune' } });
    expect(screen.getByText('Vocal Tune')).toBeTruthy();
    expect(screen.queryByText('Reverse Audio')).toBeNull();

    fireEvent.keyDown(search, { key: 'Enter' });
    expect(onRunAction).toHaveBeenCalledWith('tune');
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByLabelText('Pin Vocal Tune'));
    expect(onTogglePin).toHaveBeenCalledWith('tune');

    rerender(
      <ActionPalette
        open
        activeTrack={null}
        pinnedIds={['reverse', 'midi']}
        onClose={onClose}
        onRunAction={onRunAction}
        onTogglePin={onTogglePin}
      />,
    );
    const tuneSearch = screen.getByLabelText('Search studio actions');
    fireEvent.change(tuneSearch, { target: { value: '/tune' } });
    const tuneOption = screen.getByRole('option');
    expect(tuneOption.getAttribute('aria-disabled')).toBe('true');
    fireEvent.keyDown(tuneSearch, { key: 'Enter' });
    expect(onRunAction).toHaveBeenCalledTimes(1);
  });

  it('disables /stems action when canUseStems is false', () => {
    const onRunAction = vi.fn();
    render(
      <ActionPalette
        open
        activeTrack={sampleTrack}
        pinnedIds={['reverse']}
        canUseStems={false}
        onClose={vi.fn()}
        onRunAction={onRunAction}
        onTogglePin={vi.fn()}
      />,
    );
    const search = screen.getByLabelText('Search studio actions');
    fireEvent.change(search, { target: { value: '/stems' } });
    const stemsOption = screen.getByRole('option');
    expect(stemsOption.getAttribute('aria-disabled')).toBe('true');
    fireEvent.keyDown(search, { key: 'Enter' });
    expect(onRunAction).not.toHaveBeenCalled();
  });

  it('does not dispatch palette action when Enter is pressed on Pin/Unpin button', () => {
    const onRunAction = vi.fn();
    render(
      <ActionPalette
        open
        activeTrack={sampleTrack}
        pinnedIds={['reverse']}
        onClose={vi.fn()}
        onRunAction={onRunAction}
        onTogglePin={vi.fn()}
      />,
    );
    const pinBtn = screen.getByLabelText('Unpin Reverse Audio');
    fireEvent.keyDown(pinBtn, { key: 'Enter' });
    expect(onRunAction).not.toHaveBeenCalled();
  });

  it('truncates long target track titles with a tooltip title attribute', () => {
    const longTitle = 'upbeat synthwave with warm analog pads (Reversed) (Reversed) (Reversed)';
    render(
      <ActionPalette
        open
        activeTrack={{ ...sampleTrack, title: longTitle }}
        pinnedIds={['reverse']}
        onClose={vi.fn()}
        onRunAction={vi.fn()}
        onTogglePin={vi.fn()}
      />,
    );
    const label = screen.getByTitle(longTitle);
    expect(label.style.overflow).toBe('hidden');
    expect(label.style.textOverflow).toBe('ellipsis');
    expect(label.style.whiteSpace).toBe('nowrap');
  });
});
