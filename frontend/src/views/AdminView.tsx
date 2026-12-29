/**
 * Admin View (role = admin only):
 * 1) Users & Quotas: create user, edit quotas & feature flags (covers/stems/batch), disable/enable, reset MFA
 * 2) Housekeeping & Retention: edit retention policies + 1-Button Cleanup (Dry-Run -> native <dialog> -> Execute Cleanup with dry_run_token)
 * 3) Audit Log: filterable event table, [Verify Hash Chain], [Export JSONL] & [Export CSV]
 */

import React, { useEffect, useState } from 'react';
import {
  Check,
  CheckCircle2,
  Copy,
  Download,
  KeyRound,
  LockOpen,
  Pencil,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Trash2,
  UserPlus,
} from 'lucide-react';
import { ApiError, api } from '../api/client';
import type {
  AdminUserOut,
  AuditEventOut,
  AuditVerifyOut,
  HousekeepingDryRunOut,
  HousekeepingExecuteOut,
  QuotaOut,
  RetentionPolicyOut,
  UserRole,
} from '../types/api';
import { extractErrorMessage, formatBytes, formatDateTime } from '../utils/format';
import { ConfirmDialog } from '../components/ConfirmDialog';

type AdminTab = 'users' | 'housekeeping' | 'audit';

export interface AdminViewProps {
  currentUserId?: string;
}

export const AdminView: React.FC<AdminViewProps> = ({ currentUserId }) => {
  const [tab, setTab] = useState<AdminTab>('users');
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Users & Quotas state
  const [users, setUsers] = useState<AdminUserOut[]>([]);
  const [newEmail, setNewEmail] = useState('');
  const [newName, setNewName] = useState('');
  const [autoGenPassword, setAutoGenPassword] = useState(true);
  const [newPassword, setNewPassword] = useState('');
  const [newRole, setNewRole] = useState<UserRole>('user');
  const [creatingUser, setCreatingUser] = useState(false);

  // One-time temporary password banner state
  const [oneTimeTempPw, setOneTimeTempPw] = useState<{ email: string; tempPassword: string } | null>(null);
  const [copiedTempPw, setCopiedTempPw] = useState(false);
  const [tempPwCopyError, setTempPwCopyError] = useState<string | null>(null);

  // Edit user modal state
  const [editingUser, setEditingUser] = useState<AdminUserOut | null>(null);
  const [editDisplayName, setEditDisplayName] = useState('');
  const [editRole, setEditRole] = useState<UserRole>('user');
  const [editUserBusy, setEditUserBusy] = useState(false);
  const [editUserError, setEditUserError] = useState<string | null>(null);

  // Reset password modal state
  const [resetPwUser, setResetPwUser] = useState<AdminUserOut | null>(null);
  const [resetAutoGen, setResetAutoGen] = useState(true);
  const [resetCustomPw, setResetCustomPw] = useState('');
  const [resetPwBusy, setResetPwBusy] = useState(false);
  const [resetPwError, setResetPwError] = useState<string | null>(null);

  // Delete user modal state
  const [deletingUser, setDeletingUser] = useState<AdminUserOut | null>(null);
  const [deleteConfirmEmail, setDeleteConfirmEmail] = useState('');
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteUserError, setDeleteUserError] = useState<string | null>(null);

  const [editingQuotaUser, setEditingQuotaUser] = useState<AdminUserOut | null>(null);
  const [quotaDraft, setQuotaDraft] = useState<QuotaOut | null>(null);
  const [savingQuota, setSavingQuota] = useState(false);

  // Housekeeping & Retention state
  const [policies, setPolicies] = useState<RetentionPolicyOut[]>([]);
  const [dryRunResult, setDryRunResult] = useState<HousekeepingDryRunOut | null>(null);
  const [cleanupDialogOpen, setCleanupDialogOpen] = useState(false);
  const [cleanupBusy, setCleanupBusy] = useState(false);
  const [lastExecuteResult, setLastExecuteResult] = useState<HousekeepingExecuteOut | null>(null);

  // Audit Log state
  const [auditEvents, setAuditEvents] = useState<AuditEventOut[]>([]);
  const [auditActionFilter, setAuditActionFilter] = useState('');
  const [auditVerify, setAuditVerify] = useState<AuditVerifyOut | null>(null);
  const [verifyingChain, setVerifyingChain] = useState(false);

  const loadUsers = async () => {
    const data = await api.admin.listUsers();
    setUsers(data);
  };

  const loadPolicies = async () => {
    const data = await api.admin.listRetentionPolicies();
    setPolicies(data);
  };

  const loadAudit = async (actionFilter = auditActionFilter) => {
    const data = await api.admin.listAudit({
      action: actionFilter.trim() || undefined,
      limit: 100,
    });
    setAuditEvents(data);
  };

  const isGenericGuestEdge404 = (err: unknown): boolean => {
    if (!(err instanceof ApiError) || err.status !== 404) return false;
    // Structured JSON 404 payloads from FastAPI set `detail` to an object/array or to a
    // string equal to `err.message`, whereas non-JSON Nginx 404s set `message` to
    // "Request failed with status 404" and `detail` to raw HTML/text (or null in unit mocks).
    if (err.detail !== null && typeof err.detail === 'object') {
      return false;
    }
    const msg = err.message.trim();
    if (typeof err.detail === 'string' && err.detail.trim() === msg) {
      return false;
    }
    if (!msg) return true;
    return /^(request failed with status 404|404(\s+not found)?|not found)$/i.test(msg);
  };

  const formatAdminError = (err: unknown, fallback?: string): string => {
    if (isGenericGuestEdge404(err)) {
      return 'Admin endpoints are disabled on the external guest listener. Use the private studio URL.';
    }
    return extractErrorMessage(err, fallback);
  };

  useEffect(() => {
    setError(null);
    if (tab !== 'users') {
      setOneTimeTempPw(null);
      setCopiedTempPw(false);
      setTempPwCopyError(null);
    }
    if (tab === 'users') {
      void loadUsers().catch((e) => setError(formatAdminError(e)));
    } else if (tab === 'housekeeping') {
      void loadPolicies().catch((e) => setError(formatAdminError(e)));
    } else {
      void loadAudit().catch((e) => setError(formatAdminError(e)));
    }
  }, [tab]);

  const handleCreateUser = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    setCreatingUser(true);
    try {
      const payload = autoGenPassword
        ? {
            email: newEmail.trim(),
            display_name: newName.trim(),
            role: newRole,
            generate_temp_password: true,
          }
        : {
            email: newEmail.trim(),
            display_name: newName.trim(),
            password: newPassword,
            role: newRole,
            generate_temp_password: false,
          };
      const created = await api.admin.createUser(payload);
      setNewEmail('');
      setNewName('');
      setNewPassword('');
      if (created.temp_password) {
        setOneTimeTempPw({ email: created.email, tempPassword: created.temp_password });
        setCopiedTempPw(false);
        setTempPwCopyError(null);
      }
      setNotice(`Created user ${created.email}. Mandatory MFA enrollment will trigger on first sign-in.`);
      await loadUsers();
    } catch (err) {
      setError(formatAdminError(err, 'Failed to create user'));
    } finally {
      setCreatingUser(false);
    }
  };

  const handleCopyTempPw = async () => {
    if (!oneTimeTempPw) return;
    setTempPwCopyError(null);
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
        throw new Error('Clipboard API unavailable');
      }
      await navigator.clipboard.writeText(oneTimeTempPw.tempPassword);
      setCopiedTempPw(true);
      window.setTimeout(() => setCopiedTempPw(false), 2000);
    } catch {
      setCopiedTempPw(false);
      setTempPwCopyError(
        'Clipboard access is unavailable. Please select and copy the temporary password manually.',
      );
    }
  };

  const handleOpenEditUser = (u: AdminUserOut) => {
    setEditingUser(u);
    setEditDisplayName(u.display_name);
    setEditRole(u.role);
    setEditUserError(null);
  };

  const handleConfirmEditUser = async () => {
    if (!editingUser) return;
    const trimmedName = editDisplayName.trim();
    if (!trimmedName) {
      setEditUserError('Display name cannot be empty.');
      return;
    }
    setEditUserBusy(true);
    setEditUserError(null);
    try {
      const payload: { display_name?: string; role?: UserRole } = {
        display_name: trimmedName,
      };
      if (editingUser.id !== currentUserId) {
        payload.role = editRole;
      }
      await api.admin.updateUser(editingUser.id, payload);
      setNotice(`Updated account details for ${editingUser.email}.`);
      setEditingUser(null);
      setEditUserError(null);
      await loadUsers();
    } catch (err) {
      setEditUserError(formatAdminError(err, 'Failed to update user'));
    } finally {
      setEditUserBusy(false);
    }
  };

  const handleConfirmResetPassword = async () => {
    if (!resetPwUser) return;
    setResetPwError(null);
    if (!resetAutoGen && resetCustomPw.length < 12) {
      setResetPwError('Temporary password must be at least 12 characters.');
      return;
    }
    setResetPwBusy(true);
    setError(null);
    try {
      const res = await api.admin.resetPassword(
        resetPwUser.id,
        resetAutoGen
          ? { generate_temp_password: true }
          : { password: resetCustomPw, generate_temp_password: false },
      );
      if (res.temp_password) {
        setOneTimeTempPw({ email: resetPwUser.email, tempPassword: res.temp_password });
        setCopiedTempPw(false);
        setTempPwCopyError(null);
      }
      setNotice(`Password reset for ${resetPwUser.email}. User must change it on next login.`);
      setResetPwUser(null);
      setResetCustomPw('');
      setResetAutoGen(true);
      await loadUsers();
    } catch (err) {
      setResetPwError(formatAdminError(err, 'Failed to reset password'));
    } finally {
      setResetPwBusy(false);
    }
  };

  const handleUnlockUser = async (u: AdminUserOut) => {
    setError(null);
    try {
      await api.admin.unlockUser(u.id);
      setNotice(`Unlocked account ${u.email}.`);
      await loadUsers();
    } catch (err) {
      setError(formatAdminError(err, 'Failed to unlock user'));
    }
  };

  const handleConfirmDeleteUser = async () => {
    if (!deletingUser || deleteConfirmEmail.trim() !== deletingUser.email) return;
    setDeleteBusy(true);
    setDeleteUserError(null);
    try {
      const res = await api.admin.deleteUser(deletingUser.id);
      setNotice(
        `Deleted user ${deletingUser.email} and reclaimed ${formatBytes(res.reclaimed_bytes)}. Audit logs preserved.`,
      );
      setDeletingUser(null);
      setDeleteConfirmEmail('');
      setDeleteUserError(null);
      await loadUsers();
    } catch (err) {
      setDeleteUserError(formatAdminError(err, 'Failed to delete user'));
    } finally {
      setDeleteBusy(false);
    }
  };

  const handleToggleUserActive = async (u: AdminUserOut) => {
    setError(null);
    try {
      if (u.is_active) {
        await api.admin.disableUser(u.id);
        setNotice(`Disabled ${u.email} and revoked active sessions.`);
      } else {
        await api.admin.enableUser(u.id);
        setNotice(`Re-enabled ${u.email}.`);
      }
      await loadUsers();
    } catch (err) {
      setError(formatAdminError(err));
    }
  };

  const handleResetMfa = async (u: AdminUserOut) => {
    setError(null);
    try {
      await api.admin.resetMfa(u.id);
      setNotice(`Reset MFA for ${u.email}. User must re-enroll TOTP on next login.`);
      await loadUsers();
    } catch (err) {
      setError(formatAdminError(err));
    }
  };

  const handleSaveQuota = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editingQuotaUser || !quotaDraft) return;
    setSavingQuota(true);
    setError(null);
    try {
      await api.admin.updateQuota(editingQuotaUser.id, quotaDraft);
      setNotice(`Updated quotas and feature flags for ${editingQuotaUser.email}.`);
      setEditingQuotaUser(null);
      setQuotaDraft(null);
      await loadUsers();
    } catch (err) {
      setError(formatAdminError(err, 'Failed to save quota'));
    } finally {
      setSavingQuota(false);
    }
  };

  const handleSavePolicy = async (policy: RetentionPolicyOut) => {
    setError(null);
    try {
      await api.admin.updateRetentionPolicy(policy.policy_key, {
        enabled: policy.enabled,
        retention_value: policy.retention_value,
        retention_unit: policy.retention_unit,
      });
      setNotice(`Updated retention policy "${policy.policy_key}".`);
      await loadPolicies();
    } catch (err) {
      setError(formatAdminError(err, 'Failed to update retention policy'));
    }
  };

  const handlePreviewCleanup = async () => {
    setError(null);
    setNotice(null);
    setCleanupBusy(true);
    try {
      const preview = await api.admin.housekeepingDryRun();
      setDryRunResult(preview);
      setCleanupDialogOpen(true);
    } catch (err) {
      setError(formatAdminError(err, 'Failed to run housekeeping dry-run preview'));
    } finally {
      setCleanupBusy(false);
    }
  };

  const handleExecuteCleanup = async () => {
    if (!dryRunResult) return;
    setCleanupBusy(true);
    setError(null);
    try {
      const res = await api.admin.housekeepingExecute(dryRunResult.dry_run_token);
      setLastExecuteResult(res);
      setCleanupDialogOpen(false);
      setDryRunResult(null);
      setNotice(`Housekeeping completed: reclaimed ${formatBytes(res.reclaimed_bytes)}.`);
      await loadPolicies();
    } catch (err) {
      setError(formatAdminError(err, 'Failed to execute housekeeping cleanup'));
    } finally {
      setCleanupBusy(false);
    }
  };

  const handleVerifyAuditChain = async () => {
    setVerifyingChain(true);
    setError(null);
    try {
      const res = await api.admin.verifyAudit();
      setAuditVerify(res);
    } catch (err) {
      setError(formatAdminError(err, 'Failed to verify audit hash chain'));
    } finally {
      setVerifyingChain(false);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
      <div className="page-header">
        <div>
          <h1 className="page-title">Admin Control Center</h1>
          <p className="page-subtitle">
            Manage multi-user accounts, per-user quotas &amp; feature restrictions, dry-run housekeeping, and tamper-evident audit logs.
          </p>
        </div>

        <div className="segmented" role="tablist" aria-label="Admin sections">
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'users'}
            className={`segmented-btn${tab === 'users' ? ' is-active' : ''}`}
            onClick={() => setTab('users')}
          >
            Users &amp; Quotas
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'housekeeping'}
            className={`segmented-btn${tab === 'housekeeping' ? ' is-active' : ''}`}
            onClick={() => setTab('housekeeping')}
          >
            Housekeeping &amp; Retention
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === 'audit'}
            className={`segmented-btn${tab === 'audit' ? ' is-active' : ''}`}
            onClick={() => setTab('audit')}
          >
            Audit Log
          </button>
        </div>
      </div>

      {error && (
        <div className="banner banner-error" role="alert">
          {error}
        </div>
      )}
      {notice && <div className="banner banner-ok">{notice}</div>}

      {tab === 'users' && oneTimeTempPw && (
        <div
          className="card"
          role="status"
          data-testid="one-time-temp-password-banner"
          style={{ borderColor: 'var(--accent)', gap: 10 }}
        >
          <div className="card-header" style={{ marginBottom: 0 }}>
            <div>
              <h2 className="card-title" style={{ fontSize: 15 }}>
                Temporary Password for {oneTimeTempPw.email}
              </h2>
              <p className="page-subtitle" style={{ margin: '2px 0 0' }}>
                Shown once — share securely; user must change it on first login.
              </p>
            </div>
            <div style={{ display: 'flex', gap: 8 }}>
              <button type="button" className="btn btn-sm btn-primary" onClick={() => void handleCopyTempPw()}>
                {copiedTempPw ? <Check size={14} /> : <Copy size={14} />}
                <span>{copiedTempPw ? 'Copied' : 'Copy'}</span>
              </button>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => {
                  setOneTimeTempPw(null);
                  setCopiedTempPw(false);
                  setTempPwCopyError(null);
                }}
              >
                Dismiss
              </button>
            </div>
          </div>
          {tempPwCopyError && (
            <div className="banner banner-warn" role="alert">
              {tempPwCopyError}
            </div>
          )}
          <div
            className="recovery-code"
            data-testid="temp-password-value"
            style={{ textAlign: 'left', padding: '9px 12px', userSelect: 'all' }}
          >
            {oneTimeTempPw.tempPassword}
          </div>
        </div>
      )}

      {/* TAB 1: USERS & QUOTAS */}
      {tab === 'users' && (
        <>
          <form className="card" onSubmit={(e) => void handleCreateUser(e)}>
            <h2 className="card-title">Provision Studio User</h2>
            <div className="grid-4">
              <label className="field">
                <span className="field-label">Email</span>
                <input
                  type="email"
                  className="input"
                  required
                  placeholder="creator@studio.local"
                  value={newEmail}
                  onChange={(e) => setNewEmail(e.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">Display Name</span>
                <input
                  type="text"
                  className="input"
                  required
                  placeholder="Studio Creator"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">Temp Password (12+ chars)</span>
                <input
                  type="password"
                  className="input"
                  required={!autoGenPassword}
                  disabled={autoGenPassword}
                  minLength={12}
                  placeholder={autoGenPassword ? 'Auto-generated on submit' : 'Minimum 12 characters'}
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">Role</span>
                <select
                  className="select"
                  value={newRole}
                  onChange={(e) => setNewRole(e.target.value as UserRole)}
                >
                  <option value="user">Standard User</option>
                  <option value="admin">Administrator</option>
                </select>
              </label>
            </div>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={autoGenPassword}
                onChange={(e) => {
                  setAutoGenPassword(e.target.checked);
                  if (e.target.checked) setNewPassword('');
                }}
              />
              <span>Auto-generate temporary password</span>
            </label>
            <div>
              <button type="submit" className="btn btn-primary" disabled={creatingUser}>
                <UserPlus size={15} />
                <span>{creatingUser ? 'Creating...' : 'Create User'}</span>
              </button>
            </div>
          </form>

          <section className="card">
            <h2 className="card-title">Users &amp; Quota Restrictions ({users.length})</h2>
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>User</th>
                    <th>Role / Status</th>
                    <th>Quotas</th>
                    <th>Features</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {users.map((u) => {
                    const isSelf = Boolean(currentUserId && u.id === currentUserId);
                    return (
                      <tr key={u.id}>
                        <td>
                          <div style={{ fontWeight: 600 }}>{u.display_name}</div>
                          <div style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>{u.email}</div>
                        </td>
                        <td>
                          <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
                            <span className="badge">{u.role}</span>
                            <span className={`badge${u.is_active ? ' badge-ok' : ' badge-danger'}`}>
                              {u.is_active ? 'Active' : 'Disabled'}
                            </span>
                            <span className={`badge${u.mfa_enabled ? ' badge-ok' : ' badge-warn'}`}>
                              {u.mfa_enabled ? 'MFA On' : 'MFA Pending'}
                            </span>
                            {u.must_change_password && (
                              <span className="badge badge-warn">Password Reset Pending</span>
                            )}
                            {u.is_locked && (
                              <span className="badge badge-danger">Locked</span>
                            )}
                          </div>
                        </td>
                        <td className="mono" style={{ fontSize: 11.5 }}>
                          {u.quota.daily_job_limit}/d · {u.quota.monthly_cu_budget} CU · {u.quota.storage_quota_mb} MB
                        </td>
                        <td>
                          <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                            <span className={`badge${u.quota.can_use_covers ? ' badge-ok' : ''}`}>Covers</span>
                            <span className={`badge${u.quota.can_use_stems ? ' badge-ok' : ''}`}>Stems</span>
                            <span className={`badge${u.quota.can_use_batch ? ' badge-ok' : ''}`}>Batch</span>
                          </div>
                        </td>
                        <td>
                          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => handleOpenEditUser(u)}
                            >
                              <Pencil size={13} />
                              <span>Edit</span>
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => {
                                setResetPwUser(u);
                                setResetAutoGen(true);
                                setResetCustomPw('');
                                setResetPwError(null);
                              }}
                            >
                              <KeyRound size={13} />
                              <span>Reset Password</span>
                            </button>
                            {u.is_locked && (
                              <button
                                type="button"
                                className="btn btn-sm btn-primary"
                                onClick={() => void handleUnlockUser(u)}
                              >
                                <LockOpen size={13} />
                                <span>Unlock</span>
                              </button>
                            )}
                            <button
                              type="button"
                              className="btn btn-sm"
                              onClick={() => void handleResetMfa(u)}
                            >
                              <KeyRound size={13} />
                              <span>Reset MFA</span>
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm btn-slate"
                              onClick={() => {
                                setEditingQuotaUser(u);
                                setQuotaDraft({ ...u.quota });
                              }}
                            >
                              Edit Quota
                            </button>
                            <button
                              type="button"
                              className={`btn btn-sm${u.is_active ? ' btn-danger' : ' btn-primary'}`}
                              disabled={isSelf && u.is_active}
                              onClick={() => void handleToggleUserActive(u)}
                            >
                              {u.is_active ? 'Disable' : 'Enable'}
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm btn-danger"
                              disabled={isSelf}
                              onClick={() => {
                                setDeletingUser(u);
                                setDeleteConfirmEmail('');
                                setDeleteUserError(null);
                              }}
                            >
                              <Trash2 size={13} />
                              <span>Delete</span>
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          {editingQuotaUser && quotaDraft && (
            <form className="card" onSubmit={(e) => void handleSaveQuota(e)}>
              <div className="card-header">
                <h2 className="card-title">Edit Quota: {editingQuotaUser.email}</h2>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => {
                    setEditingQuotaUser(null);
                    setQuotaDraft(null);
                  }}
                >
                  Cancel
                </button>
              </div>

              <div className="grid-3">
                <label className="field">
                  <span className="field-label">Daily Job Limit</span>
                  <input
                    type="number"
                    className="input mono"
                    min={0}
                    value={quotaDraft.daily_job_limit}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, daily_job_limit: Number(e.target.value) })}
                  />
                </label>
                <label className="field">
                  <span className="field-label">Monthly Job Limit</span>
                  <input
                    type="number"
                    className="input mono"
                    min={0}
                    value={quotaDraft.monthly_job_limit}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, monthly_job_limit: Number(e.target.value) })}
                  />
                </label>
                <label className="field">
                  <span className="field-label">Max Batch Size</span>
                  <input
                    type="number"
                    className="input mono"
                    min={1}
                    max={100}
                    value={quotaDraft.max_batch_size}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, max_batch_size: Number(e.target.value) })}
                  />
                </label>
                <label className="field">
                  <span className="field-label">Monthly CU Budget</span>
                  <input
                    type="number"
                    className="input mono"
                    min={0}
                    step={0.5}
                    value={quotaDraft.monthly_cu_budget}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, monthly_cu_budget: Number(e.target.value) })}
                  />
                </label>
                <label className="field">
                  <span className="field-label">Monthly GPU Minutes</span>
                  <input
                    type="number"
                    className="input mono"
                    min={0}
                    value={quotaDraft.monthly_gpu_minutes_budget}
                    onChange={(e) =>
                      setQuotaDraft({ ...quotaDraft, monthly_gpu_minutes_budget: Number(e.target.value) })
                    }
                  />
                </label>
                <label className="field">
                  <span className="field-label">Storage Quota (MB)</span>
                  <input
                    type="number"
                    className="input mono"
                    min={1}
                    value={quotaDraft.storage_quota_mb}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, storage_quota_mb: Number(e.target.value) })}
                  />
                </label>
              </div>

              <div className="chip-row" style={{ gap: 16 }}>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={quotaDraft.can_use_covers}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, can_use_covers: e.target.checked })}
                  />
                  <span>Allow Covers / Audio Seeds</span>
                </label>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={quotaDraft.can_use_stems}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, can_use_stems: e.target.checked })}
                  />
                  <span>Allow 4-Stem Separation</span>
                </label>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={quotaDraft.can_use_batch}
                    onChange={(e) => setQuotaDraft({ ...quotaDraft, can_use_batch: e.target.checked })}
                  />
                  <span>Allow Bulk Batch Queue</span>
                </label>
              </div>

              <div>
                <button type="submit" className="btn btn-primary" disabled={savingQuota}>
                  {savingQuota ? 'Saving Quota...' : 'Save Quota & Restrictions'}
                </button>
              </div>
            </form>
          )}
        </>
      )}

      {/* TAB 2: HOUSEKEEPING & RETENTION */}
      {tab === 'housekeeping' && (
        <>
          <section className="card">
            <div className="card-header">
              <div>
                <h2 className="card-title">1-Button Ad-Hoc Cleanup (Mandatory Dry-Run)</h2>
                <p className="page-subtitle" style={{ margin: 0 }}>
                  Previews exact eligible items and reclaimable storage first. Starred tracks are NEVER deleted.
                </p>
              </div>
              <button
                type="button"
                className="btn btn-primary"
                disabled={cleanupBusy}
                onClick={() => void handlePreviewCleanup()}
              >
                <Trash2 size={15} />
                <span>{cleanupBusy ? 'Scanning...' : 'Preview Cleanup (Dry Run)'}</span>
              </button>
            </div>

            {lastExecuteResult && (
              <div className="banner banner-ok">
                <span>
                  Last execution reclaimed <strong>{formatBytes(lastExecuteResult.reclaimed_bytes)}</strong> (tracks:{' '}
                  {lastExecuteResult.deleted_counts.track || 0}, stems:{' '}
                  {lastExecuteResult.deleted_counts.track_stem || 0}, temp:{' '}
                  {lastExecuteResult.deleted_counts.temp_artifact || 0}, sessions:{' '}
                  {lastExecuteResult.deleted_counts.session || 0}).
                </span>
              </div>
            )}
          </section>

          <section className="card">
            <h2 className="card-title">Scheduled Retention Policies</h2>
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Policy</th>
                    <th>Enabled</th>
                    <th>Retention Window</th>
                    <th>Last Run / Reclaimed</th>
                    <th>Save</th>
                  </tr>
                </thead>
                <tbody>
                  {policies.map((pol, idx) => (
                    <tr key={pol.policy_key}>
                      <td className="mono" style={{ fontWeight: 600 }}>
                        {pol.policy_key}
                      </td>
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`Enable ${pol.policy_key}`}
                          checked={pol.enabled}
                          onChange={(e) => {
                            const next = [...policies];
                            next[idx] = { ...pol, enabled: e.target.checked };
                            setPolicies(next);
                          }}
                        />
                      </td>
                      <td>
                        <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                          <input
                            type="number"
                            className="input mono"
                            style={{ width: 90 }}
                            min={0}
                            value={pol.retention_value}
                            aria-label={`${pol.policy_key} retention value`}
                            onChange={(e) => {
                              const next = [...policies];
                              next[idx] = { ...pol, retention_value: Number(e.target.value) };
                              setPolicies(next);
                            }}
                          />
                          <span className="mono">{pol.retention_unit}</span>
                        </div>
                      </td>
                      <td style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                        {pol.last_run_at ? formatDateTime(pol.last_run_at) : 'Never'} ·{' '}
                        {formatBytes(pol.last_reclaimed_bytes)}
                      </td>
                      <td>
                        <button
                          type="button"
                          className="btn btn-sm btn-slate"
                          onClick={() => void handleSavePolicy(pol)}
                        >
                          Save
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {/* TAB 3: AUDIT LOG */}
      {tab === 'audit' && (
        <section className="card">
          <div className="card-header">
            <h2 className="card-title">Tamper-Evident Audit Log</h2>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button
                type="button"
                className="btn btn-sm btn-slate"
                disabled={verifyingChain}
                onClick={() => void handleVerifyAuditChain()}
              >
                <Sparkles size={14} />
                <span>{verifyingChain ? 'Verifying...' : 'Verify Hash Chain'}</span>
              </button>
              <a
                className="btn btn-sm"
                href={api.admin.auditExportUrl('jsonl', { action: auditActionFilter || undefined })}
                download
              >
                <Download size={14} />
                <span>Export JSONL</span>
              </a>
              <a
                className="btn btn-sm"
                href={api.admin.auditExportUrl('csv', { action: auditActionFilter || undefined })}
                download
              >
                <Download size={14} />
                <span>Export CSV</span>
              </a>
            </div>
          </div>

          {auditVerify && (
            <div className={`banner ${auditVerify.valid ? 'banner-ok' : 'banner-error'}`} data-testid="audit-verify-result">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                {auditVerify.valid ? <CheckCircle2 size={16} /> : <ShieldAlert size={16} />}
                {auditVerify.valid
                  ? `Hash chain intact across ${auditVerify.checked_count} events (head ${auditVerify.head_hash?.slice(0, 12)}...).`
                  : `Hash chain BROKEN at seq_id ${auditVerify.broken_seq_id}: ${auditVerify.reason}`}
              </span>
            </div>
          )}

          <form
            onSubmit={(e) => {
              e.preventDefault();
              setError(null);
              void loadAudit(auditActionFilter).catch((err) =>
                setError(formatAdminError(err, 'Failed to filter audit log')),
              );
            }}
            style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}
          >
            <input
              type="text"
              className="input"
              style={{ maxWidth: 280 }}
              placeholder="Filter by action (e.g. auth.login_password_ok)"
              value={auditActionFilter}
              onChange={(e) => setAuditActionFilter(e.target.value)}
            />
            <button type="submit" className="btn btn-sm">
              <RefreshCw size={13} />
              <span>Filter</span>
            </button>
          </form>

          <div className="table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Seq</th>
                  <th>Timestamp</th>
                  <th>Action</th>
                  <th>Target</th>
                  <th>IP</th>
                  <th>Entry Hash</th>
                </tr>
              </thead>
              <tbody>
                {auditEvents.map((ev) => (
                  <tr key={ev.event_id}>
                    <td className="mono">{ev.seq_id}</td>
                    <td style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
                      {formatDateTime(ev.timestamp_utc)}
                    </td>
                    <td className="mono" style={{ fontWeight: 600 }}>
                      {ev.action}
                    </td>
                    <td className="mono" style={{ fontSize: 11.5 }}>
                      {ev.target_type ? `${ev.target_type}:${ev.target_id || ''}` : '—'}
                    </td>
                    <td className="mono" style={{ fontSize: 11.5 }}>
                      {ev.ip_address || '—'}
                    </td>
                    <td className="mono" style={{ fontSize: 11, color: 'var(--fg-muted)' }}>
                      {ev.entry_hash.slice(0, 14)}…
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* NATIVE <dialog> FOR EDIT USER */}
      <ConfirmDialog
        open={Boolean(editingUser)}
        title={editingUser ? `Edit User: ${editingUser.email}` : 'Edit User'}
        confirmLabel="Save Changes"
        confirmTone="primary"
        busy={editUserBusy}
        onConfirm={handleConfirmEditUser}
        onClose={() => {
          setEditingUser(null);
          setEditUserError(null);
        }}
      >
        {editingUser && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {editUserError && (
              <div className="banner banner-error" role="alert">
                {editUserError}
              </div>
            )}
            <label className="field">
              <span className="field-label">Display Name</span>
              <input
                type="text"
                className="input"
                value={editDisplayName}
                onChange={(e) => setEditDisplayName(e.target.value)}
              />
            </label>
            <div className="field">
              <label className="field">
                <span className="field-label">Role</span>
                <select
                  className="select"
                  disabled={Boolean(currentUserId && editingUser.id === currentUserId)}
                  value={editRole}
                  onChange={(e) => setEditRole(e.target.value as UserRole)}
                >
                  <option value="user">Standard User</option>
                  <option value="admin">Administrator</option>
                </select>
              </label>
              {currentUserId && editingUser.id === currentUserId && (
                <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>
                  You cannot change or demote your own role.
                </span>
              )}
            </div>
          </div>
        )}
      </ConfirmDialog>

      {/* NATIVE <dialog> FOR RESET USER PASSWORD */}
      <ConfirmDialog
        open={Boolean(resetPwUser)}
        title={resetPwUser ? `Reset Password: ${resetPwUser.email}` : 'Reset Password'}
        confirmLabel="Reset Password"
        confirmTone="primary"
        busy={resetPwBusy}
        onConfirm={handleConfirmResetPassword}
        onClose={() => {
          setResetPwUser(null);
          setResetCustomPw('');
          setResetAutoGen(true);
          setResetPwError(null);
        }}
      >
        {resetPwUser && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <p style={{ margin: 0, fontSize: 13, color: 'var(--fg-muted)' }}>
              The user will be required to change this temporary password on their next sign-in.
            </p>
            {resetPwError && (
              <div className="banner banner-error" role="alert">
                {resetPwError}
              </div>
            )}
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 13, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={resetAutoGen}
                onChange={(e) => {
                  setResetAutoGen(e.target.checked);
                  if (e.target.checked) setResetCustomPw('');
                }}
              />
              <span>Auto-generate temporary password</span>
            </label>
            {!resetAutoGen && (
              <label className="field">
                <span className="field-label">Custom Temporary Password (12+ chars)</span>
                <input
                  type="password"
                  className="input"
                  minLength={12}
                  value={resetCustomPw}
                  onChange={(e) => setResetCustomPw(e.target.value)}
                />
              </label>
            )}
          </div>
        )}
      </ConfirmDialog>

      {/* NATIVE <dialog> FOR DELETE USER */}
      <ConfirmDialog
        open={Boolean(deletingUser)}
        title={deletingUser ? `Permanently Delete ${deletingUser.email}?` : 'Delete User'}
        confirmLabel="Permanently Delete User"
        confirmTone="danger"
        confirmDisabled={!deletingUser || deleteConfirmEmail.trim() !== deletingUser.email}
        busy={deleteBusy}
        onConfirm={handleConfirmDeleteUser}
        onClose={() => {
          setDeletingUser(null);
          setDeleteConfirmEmail('');
          setDeleteUserError(null);
        }}
      >
        {deletingUser && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {deleteUserError && (
              <div className="banner banner-error" role="alert">
                {deleteUserError}
              </div>
            )}
            <div className="banner banner-error">
              This action is irreversible. All workspaces, tracks, audio seeds, stems, jobs, and audio files owned by{' '}
              <strong>{deletingUser.email}</strong> will be permanently deleted. Tamper-evident audit log entries are preserved.
            </div>
            <label className="field">
              <span className="field-label">
                Type <strong>{deletingUser.email}</strong> to confirm deletion
              </span>
              <input
                type="email"
                className="input"
                placeholder={deletingUser.email}
                value={deleteConfirmEmail}
                onChange={(e) => setDeleteConfirmEmail(e.target.value)}
              />
            </label>
          </div>
        )}
      </ConfirmDialog>

      {/* NATIVE <dialog> FOR 1-BUTTON DRY-RUN -> EXECUTE CLEANUP */}
      <ConfirmDialog
        open={cleanupDialogOpen && Boolean(dryRunResult)}
        title="Confirm Housekeeping Cleanup"
        confirmLabel="Confirm & Execute Cleanup"
        confirmTone="danger"
        busy={cleanupBusy}
        onConfirm={handleExecuteCleanup}
        onClose={() => setCleanupDialogOpen(false)}
      >
        {dryRunResult && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <div className="banner banner-ok" style={{ fontSize: 12.5 }}>
              Starred tracks are strictly preserved and excluded from deletion.
            </div>
            <div className="grid-2">
              <div className="metric-card">
                <span className="metric-label">Eligible Items</span>
                <span className="metric-value mono">{dryRunResult.candidate_count}</span>
              </div>
              <div className="metric-card">
                <span className="metric-label">Reclaimable Storage</span>
                <span className="metric-value mono">{formatBytes(dryRunResult.reclaimable_bytes)}</span>
              </div>
            </div>
            {dryRunResult.candidates.length > 0 ? (
              <div
                style={{
                  maxHeight: 160,
                  overflowY: 'auto',
                  border: '1px solid var(--border)',
                  borderRadius: 9,
                  padding: 8,
                  fontSize: 12,
                }}
                className="mono"
              >
                {dryRunResult.candidates.slice(0, 20).map((c) => (
                  <div key={`${c.item_type}-${c.item_id}`}>
                    [{c.policy_key}] {c.rel_id} ({formatBytes(c.size_bytes)})
                  </div>
                ))}
              </div>
            ) : (
              <p style={{ margin: 0, fontSize: 13, color: 'var(--fg-muted)' }}>
                Zero expired items matched your active retention policies. Confirming will record an audited zero-item housekeeping run.
              </p>
            )}
          </div>
        )}
      </ConfirmDialog>
    </div>
  );
};
