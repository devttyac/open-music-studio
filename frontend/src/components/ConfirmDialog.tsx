/**
 * Native `<dialog>` confirmation modal following modern web standards:
 * - Opens via `showModal()`
 * - Sets `aria-labelledby`, NO redundant `role="dialog"` or `aria-modal`
 * - Puts `autoFocus` on Cancel button for destructive actions
 * - Resets `dialog.returnValue = ''` on close
 */

import React, { useEffect, useId, useRef } from 'react';

export interface ConfirmDialogProps {
  open: boolean;
  title: string;
  confirmLabel?: string;
  cancelLabel?: string;
  confirmTone?: 'danger' | 'primary' | 'slate';
  confirmDisabled?: boolean;
  busy?: boolean;
  onConfirm: () => void | Promise<void>;
  onClose: () => void;
  children: React.ReactNode;
}

export const ConfirmDialog: React.FC<ConfirmDialogProps> = ({
  open,
  title,
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  confirmTone = 'danger',
  confirmDisabled = false,
  busy = false,
  onConfirm,
  onClose,
  children,
}) => {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const titleId = useId();

  useEffect(() => {
    const el = dialogRef.current;
    if (!el) return;
    if (open) {
      if (!el.open) {
        if (typeof el.showModal === 'function') {
          el.showModal();
        } else {
          el.setAttribute('open', '');
        }
      }
      cancelBtnRef.current?.focus();
    } else if (el.open) {
      el.close();
      el.returnValue = '';
    }
  }, [open]);

  const handleClose = () => {
    const el = dialogRef.current;
    if (el) {
      el.returnValue = '';
    }
    onClose();
  };

  const confirmClass =
    confirmTone === 'danger'
      ? 'btn btn-danger'
      : confirmTone === 'slate'
        ? 'btn btn-slate'
        : 'btn btn-primary';

  return (
    <dialog
      ref={dialogRef}
      className="oms-dialog"
      aria-labelledby={titleId}
      onClose={handleClose}
      onCancel={(e) => {
        e.preventDefault();
        handleClose();
      }}
    >
      <div className="oms-dialog-body">
        <h2 id={titleId} className="oms-dialog-title">
          {title}
        </h2>
        <div>{children}</div>
      </div>
      <div className="oms-dialog-actions">
        <button
          ref={cancelBtnRef}
          type="button"
          className="btn"
          autoFocus
          disabled={busy}
          onClick={handleClose}
        >
          {cancelLabel}
        </button>
        <button
          type="button"
          className={confirmClass}
          disabled={confirmDisabled || busy}
          onClick={() => void onConfirm()}
        >
          {busy ? 'Working...' : confirmLabel}
        </button>
      </div>
    </dialog>
  );
};
