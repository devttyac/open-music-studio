/**
 * Context-aware Actions & `/` Slash-Command Palette with keyboard navigation
 * and allowlisted localStorage shortcut pinning.
 */

import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  BookOpen,
  Command,
  Copy,
  Download,
  FileMusic,
  Film,
  Layers,
  Library,
  Mic,
  Pin,
  PinOff,
  RotateCcw,
  Scissors,
  Sliders,
  Sparkles,
  Wand2,
  X,
} from 'lucide-react';
import type { TrackOut } from '../types/api';

export type StudioActionId =
  | 'reverse'
  | 'midi'
  | 'tune'
  | 'cover'
  | 'repaint'
  | 'extend'
  | 'stems'
  | 'download'
  | 'create'
  | 'batch'
  | 'library'
  | 'seeds'
  | 'wiki'
  | 'tutorials';

export interface StudioActionItem {
  id: StudioActionId;
  slash: string;
  label: string;
  description: string;
  category: 'Track' | 'Studio';
  requiresTrack: boolean;
  costHint?: string;
}

export const PINNED_ACTIONS_STORAGE_KEY = 'oms.pinned_actions.v1';

export const STUDIO_ACTIONS: readonly StudioActionItem[] = [
  {
    id: 'reverse',
    slash: '/reverse',
    label: 'Reverse Audio',
    description: 'Create a reversed copy of the active track locally ($0 GPU)',
    category: 'Track',
    requiresTrack: true,
    costHint: 'VPS · Instant',
  },
  {
    id: 'midi',
    slash: '/midi',
    label: 'Audio to MIDI (.mid)',
    description: 'Transcribe the active track into a downloadable Standard MIDI File',
    category: 'Track',
    requiresTrack: true,
    costHint: 'VPS · .mid',
  },
  {
    id: 'tune',
    slash: '/tune',
    label: 'Vocal Tune',
    description: 'Pitch-correct vocals with scale quantization & formant preservation ($0 GPU)',
    category: 'Track',
    requiresTrack: true,
    costHint: 'VPS · DSP',
  },
  {
    id: 'cover',
    slash: '/cover',
    label: 'Open in Create',
    description: 'Jump to Create to generate a new take or cover variation',
    category: 'Track',
    requiresTrack: true,
  },
  {
    id: 'repaint',
    slash: '/repaint',
    label: 'Repaint Section',
    description: 'Open the active track in Studio to repaint a waveform region',
    category: 'Track',
    requiresTrack: true,
    costHint: 'GPU',
  },
  {
    id: 'extend',
    slash: '/extend',
    label: 'Extend Track',
    description: 'Open the active track in Studio to extend its arrangement',
    category: 'Track',
    requiresTrack: true,
    costHint: 'GPU',
  },
  {
    id: 'stems',
    slash: '/stems',
    label: 'Split 4 Stems',
    description: 'Queue Demucs 4-stem separation (vocals, drums, bass, other)',
    category: 'Track',
    requiresTrack: true,
    costHint: 'GPU',
  },
  {
    id: 'download',
    slash: '/download',
    label: 'Download Track WAV',
    description: 'Download the active track master WAV audio',
    category: 'Track',
    requiresTrack: true,
  },
  {
    id: 'create',
    slash: '/create',
    label: 'New Track',
    description: 'Switch to the Create composer view',
    category: 'Studio',
    requiresTrack: false,
  },
  {
    id: 'batch',
    slash: '/batch',
    label: 'Batch Queue',
    description: 'Open the batch generation queue',
    category: 'Studio',
    requiresTrack: false,
  },
  {
    id: 'library',
    slash: '/library',
    label: 'Track Library',
    description: 'Browse, filter, and manage saved tracks',
    category: 'Studio',
    requiresTrack: false,
  },
  {
    id: 'seeds',
    slash: '/seeds',
    label: 'Seeds & Voices',
    description: 'Manage uploaded audio seeds and mic recordings',
    category: 'Studio',
    requiresTrack: false,
  },
  {
    id: 'wiki',
    slash: '/wiki',
    label: 'Studio Wiki',
    description: 'Open the in-app User & Ops documentation',
    category: 'Studio',
    requiresTrack: false,
  },
  {
    id: 'tutorials',
    slash: '/tutorials',
    label: 'Video Tutorials',
    description: 'Open Help & Ops Wiki video tutorials hub',
    category: 'Studio',
    requiresTrack: false,
  },
] as const;

const VALID_ACTION_IDS = new Set<StudioActionId>(STUDIO_ACTIONS.map((a) => a.id));

export function loadPinnedActionIds(): StudioActionId[] {
  try {
    const raw = window.localStorage.getItem(PINNED_ACTIONS_STORAGE_KEY);
    if (!raw) return ['reverse', 'midi'];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return ['reverse', 'midi'];
    const valid: StudioActionId[] = [];
    for (const item of parsed) {
      if (typeof item === 'string' && VALID_ACTION_IDS.has(item as StudioActionId)) {
        const id = item as StudioActionId;
        if (!valid.includes(id)) valid.push(id);
      }
    }
    return valid;
  } catch {
    return ['reverse', 'midi'];
  }
}

export function savePinnedActionIds(ids: StudioActionId[]): void {
  try {
    const sanitized = ids.filter((id) => VALID_ACTION_IDS.has(id));
    window.localStorage.setItem(PINNED_ACTIONS_STORAGE_KEY, JSON.stringify(sanitized));
  } catch {
    // Ignore storage quota/availability errors in restricted browser contexts.
  }
}

export function getActionIcon(id: StudioActionId): React.ReactNode {
  switch (id) {
    case 'reverse':
      return <RotateCcw size={14} />;
    case 'midi':
      return <FileMusic size={14} />;
    case 'tune':
      return <Sliders size={14} />;
    case 'cover':
      return <Copy size={14} />;
    case 'repaint':
      return <Scissors size={14} />;
    case 'extend':
      return <Wand2 size={14} />;
    case 'stems':
      return <Layers size={14} />;
    case 'download':
      return <Download size={14} />;
    case 'create':
      return <Sparkles size={14} />;
    case 'batch':
      return <Command size={14} />;
    case 'library':
      return <Library size={14} />;
    case 'seeds':
      return <Mic size={14} />;
    case 'wiki':
      return <BookOpen size={14} />;
    case 'tutorials':
      return <Film size={14} />;
  }
}

export interface ActionPaletteProps {
  open: boolean;
  activeTrack: TrackOut | null;
  pinnedIds: StudioActionId[];
  canUseStems?: boolean;
  onClose: () => void;
  onRunAction: (actionId: StudioActionId) => void;
  onTogglePin: (actionId: StudioActionId) => void;
}

export const ActionPalette: React.FC<ActionPaletteProps> = ({
  open,
  activeTrack,
  pinnedIds,
  canUseStems = true,
  onClose,
  onRunAction,
  onTogglePin,
}) => {
  const [query, setQuery] = useState('');
  const [selectedIndex, setSelectedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setQuery('');
    setSelectedIndex(0);
    const id = window.setTimeout(() => inputRef.current?.focus(), 0);
    return () => window.clearTimeout(id);
  }, [open]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase().replace(/^\/+/, '');
    if (!q) return [...STUDIO_ACTIONS];
    return STUDIO_ACTIONS.filter(
      (a) =>
        a.slash.toLowerCase().includes(q) ||
        a.label.toLowerCase().includes(q) ||
        a.description.toLowerCase().includes(q) ||
        a.category.toLowerCase().includes(q),
    );
  }, [query]);

  useEffect(() => {
    if (selectedIndex >= filtered.length) {
      setSelectedIndex(Math.max(0, filtered.length - 1));
    }
  }, [filtered.length, selectedIndex]);

  if (!open) return null;

  const handleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      onClose();
      return;
    }
    if (e.target !== inputRef.current) {
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (filtered.length > 0) {
        setSelectedIndex((prev) => (prev + 1) % filtered.length);
      }
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (filtered.length > 0) {
        setSelectedIndex((prev) => (prev - 1 + filtered.length) % filtered.length);
      }
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      const item = filtered[selectedIndex];
      if (!item) return;
      const disabled = (item.requiresTrack && !activeTrack) || (item.id === 'stems' && !canUseStems);
      if (disabled) return;
      onRunAction(item.id);
      onClose();
    }
  };

  return (
    <div
      className="modal-backdrop"
      role="presentation"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      onKeyDown={handleKeyDown}
    >
      <div
        className="card"
        role="dialog"
        aria-modal="true"
        aria-label="Studio Actions Command Palette"
        style={{
          width: '100%',
          maxWidth: 560,
          padding: 0,
          overflow: 'hidden',
          boxShadow: 'var(--shadow-lg, 0 24px 60px rgba(0,0,0,0.35))',
        }}
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 10,
            padding: '12px 14px',
            borderBottom: '1px solid var(--border)',
          }}
        >
          <Command size={16} aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            className="input"
            aria-label="Search studio actions"
            placeholder="Type a command like /reverse, /midi, /stems…"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelectedIndex(0);
            }}
            style={{ border: 0, background: 'transparent', padding: '4px 0', flex: 1, boxShadow: 'none' }}
          />
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            aria-label="Close actions palette"
            onClick={onClose}
          >
            <X size={14} />
          </button>
        </div>

        <div
          style={{
            padding: '8px 14px',
            fontSize: 12,
            color: 'var(--fg-muted)',
            borderBottom: '1px solid var(--border)',
            display: 'flex',
            justifyContent: 'space-between',
            gap: 8,
          }}
        >
          <span
            title={activeTrack?.title}
            style={{
              minWidth: 0,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {activeTrack ? (
              <>
                Target track: <strong>{activeTrack.title}</strong>
              </>
            ) : (
              'No track selected — track actions are disabled'
            )}
          </span>
          <span className="mono" style={{ flexShrink: 0 }}>↑↓ · Enter · Esc</span>
        </div>

        <div
          role="listbox"
          aria-label="Available actions"
          style={{ maxHeight: 340, overflowY: 'auto', padding: 8, display: 'flex', flexDirection: 'column', gap: 4 }}
        >
          {filtered.length === 0 ? (
            <div style={{ padding: 18, textAlign: 'center', fontSize: 13, color: 'var(--fg-muted)' }}>
              No matching actions for &ldquo;{query}&rdquo;.
            </div>
          ) : (
            filtered.map((item, idx) => {
              const disabled = (item.requiresTrack && !activeTrack) || (item.id === 'stems' && !canUseStems);
              const isSelected = idx === selectedIndex;
              const isPinned = pinnedIds.includes(item.id);
              return (
                <div
                  key={item.id}
                  role="option"
                  aria-selected={isSelected}
                  aria-disabled={disabled}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                    borderRadius: 8,
                    padding: '6px 8px',
                    background: isSelected ? 'var(--bg-subtle, rgba(128,128,128,0.12))' : 'transparent',
                    opacity: disabled ? 0.48 : 1,
                  }}
                >
                  <button
                    type="button"
                    disabled={disabled}
                    onMouseEnter={() => setSelectedIndex(idx)}
                    onClick={() => {
                      if (disabled) return;
                      onRunAction(item.id);
                      onClose();
                    }}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 10,
                      flex: 1,
                      border: 0,
                      background: 'transparent',
                      color: 'inherit',
                      textAlign: 'left',
                      cursor: disabled ? 'not-allowed' : 'pointer',
                      padding: 2,
                    }}
                  >
                    <span style={{ display: 'inline-flex', alignItems: 'center' }}>{getActionIcon(item.id)}</span>
                    <span style={{ display: 'flex', flexDirection: 'column', minWidth: 0, flex: 1 }}>
                      <span style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: 600, fontSize: 13 }}>
                        <span>{item.label}</span>
                        <code className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)', fontWeight: 400 }}>
                          {item.slash}
                        </code>
                      </span>
                      <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{item.description}</span>
                    </span>
                    {item.costHint && (
                      <span className="badge badge-slate" style={{ flexShrink: 0 }}>
                        {item.costHint}
                      </span>
                    )}
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    aria-label={isPinned ? `Unpin ${item.label}` : `Pin ${item.label}`}
                    title={isPinned ? 'Unpin from Studio bar' : 'Pin to Studio bar'}
                    aria-pressed={isPinned}
                    onClick={() => onTogglePin(item.id)}
                  >
                    {isPinned ? <PinOff size={13} /> : <Pin size={13} />}
                  </button>
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
};
