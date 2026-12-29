/**
 * Authentication & Mandatory RFC 6238 TOTP MFA Flow:
 * 1) Password Login
 * 2) Mandatory TOTP Enrollment (Offline SVG QR + Manual Base32 Secret + 6-digit code verify)
 * 3) One-Time 10 Recovery Codes (Copy / Download + acknowledgment checkbox)
 * 4) Returning User MFA Verify (6-digit TOTP tab OR single-use Recovery Code tab)
 */

import React, { useEffect, useState } from 'react';
import { Check, Copy, Download, KeyRound, Moon, ShieldCheck, Sun } from 'lucide-react';
import { api } from '../api/client';
import type { MFASetupResponse } from '../types/api';
import { extractErrorMessage } from '../utils/format';
import { OfflineQrCode } from '../utils/qr';
import { BrandMark } from '../components/BrandMark';
import type { ResolvedTheme, ThemePreference } from '../utils/theme';

export type AuthStep =
  | 'login'
  | 'mfa_enroll'
  | 'mfa_recovery_codes'
  | 'mfa_verify'
  | 'force_password_change';

export interface AuthViewProps {
  initialStep: AuthStep;
  accountEmail?: string;
  resolvedTheme: ResolvedTheme;
  onChangeTheme: (pref: ThemePreference) => void;
  onAuthenticated: () => Promise<void>;
}

export const AuthView: React.FC<AuthViewProps> = ({
  initialStep,
  accountEmail = '',
  resolvedTheme,
  onChangeTheme,
  onAuthenticated,
}) => {
  const [step, setStep] = useState<AuthStep>(initialStep);
  const [email, setEmail] = useState(accountEmail);
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Enrollment state
  const [mfaSetup, setMfaSetup] = useState<MFASetupResponse | null>(null);
  const [enrollCode, setEnrollCode] = useState('');
  const [recoveryCodes, setRecoveryCodes] = useState<string[]>([]);
  const [ackSaved, setAckSaved] = useState(false);
  const [copied, setCopied] = useState(false);

  // Verify state
  const [verifyTab, setVerifyTab] = useState<'totp' | 'recovery'>('totp');
  const [verifyCode, setVerifyCode] = useState('');
  const [recoveryInput, setRecoveryInput] = useState('');

  // Forced password change state
  const [currentTempPassword, setCurrentTempPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmNewPassword, setConfirmNewPassword] = useState('');

  useEffect(() => {
    setStep(initialStep);
  }, [initialStep]);

  useEffect(() => {
    if (step !== 'mfa_enroll') {
      setMfaSetup(null);
      setEnrollCode('');
    }
    if (step !== 'mfa_recovery_codes') {
      setRecoveryCodes([]);
      setAckSaved(false);
      setCopied(false);
    }
  }, [step]);

  useEffect(() => {
    if (accountEmail) {
      setEmail(accountEmail);
    }
  }, [accountEmail]);

  useEffect(() => {
    if (step === 'mfa_enroll' && !mfaSetup) {
      let cancelled = false;
      setBusy(true);
      api.auth
        .setupMfa()
        .then((res) => {
          if (!cancelled) setMfaSetup(res);
        })
        .catch((err) => {
          if (!cancelled) setError(extractErrorMessage(err, 'Failed to start MFA enrollment'));
        })
        .finally(() => {
          if (!cancelled) setBusy(false);
        });
      return () => {
        cancelled = true;
      };
    }
    return undefined;
  }, [step, mfaSetup]);

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    setBusy(true);
    try {
      const res = await api.auth.login(email.trim(), password);
      setPassword('');
      if (res.mfa_verified && res.must_change_password) {
        setStep('force_password_change');
      } else if (res.mfa_verified) {
        await onAuthenticated();
      } else if (!res.mfa_enrolled) {
        setMfaSetup(null);
        setStep('mfa_enroll');
      } else {
        setStep('mfa_verify');
      }
    } catch (err) {
      setError(extractErrorMessage(err, 'Invalid credentials'));
    } finally {
      setBusy(false);
    }
  };

  const handleVerifyEnroll = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const res = await api.auth.verifyEnrollMfa(enrollCode.trim());
      if (res.recovery_codes && res.recovery_codes.length > 0) {
        setRecoveryCodes(res.recovery_codes);
        setAckSaved(false);
        setStep('mfa_recovery_codes');
      } else {
        await onAuthenticated();
      }
    } catch (err) {
      setError(extractErrorMessage(err, 'Invalid 6-digit authenticator code'));
    } finally {
      setBusy(false);
    }
  };

  const handleVerifyMfa = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    setBusy(true);
    try {
      const res =
        verifyTab === 'totp'
          ? await api.auth.verifyMfa(verifyCode.trim())
          : await api.auth.verifyRecoveryCode(recoveryInput.trim());
      if (res.warning) {
        setNotice(res.warning);
      }
      await onAuthenticated();
    } catch (err) {
      setError(extractErrorMessage(err, 'MFA verification failed'));
    } finally {
      setBusy(false);
    }
  };

  const handleForcePasswordChange = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    if (newPassword.length < 12) {
      setError('New password must be at least 12 characters.');
      return;
    }
    if (newPassword !== confirmNewPassword) {
      setError('New passwords do not match.');
      return;
    }
    setBusy(true);
    try {
      await api.auth.changePassword(currentTempPassword, newPassword);
      setCurrentTempPassword('');
      setNewPassword('');
      setConfirmNewPassword('');
      await onAuthenticated();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to change password'));
    } finally {
      setBusy(false);
    }
  };

  const handleForcePasswordSignOut = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await api.auth.logout();
    } catch {
      // Proceed to clear local auth view state even if server session is already gone
    } finally {
      setCurrentTempPassword('');
      setNewPassword('');
      setConfirmNewPassword('');
      setEmail('');
      setPassword('');
      setMfaSetup(null);
      setRecoveryCodes([]);
      setAckSaved(false);
      setStep('login');
      setBusy(false);
    }
  };

  const handleCopyCodes = async () => {
    setNotice(null);
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
        throw new Error('Clipboard API unavailable');
      }
      await navigator.clipboard.writeText(recoveryCodes.join('\n'));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
      setNotice(
        'Clipboard access is unavailable. Please select and copy the recovery codes manually.',
      );
    }
  };

  const handleDownloadCodes = () => {
    const blob = new Blob(
      [
        `Open Music Studio — Single-Use MFA Recovery Codes\nAccount: ${email || mfaSetup?.account_name || 'studio-user'}\n\n${recoveryCodes.join('\n')}\n`,
      ],
      { type: 'text/plain;charset=utf-8' },
    );
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'open-music-studio-recovery-codes.txt';
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 5000);
  };

  return (
    <div className="auth-screen">
      <div className="auth-card">
        <div className="take-row">
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <BrandMark size={30} />
            <div className="wordmark-stack">
              <span className="wordmark-text">OPEN MUSIC</span>
              <span className="wordmark-sub">Self-Hosted AI Music Studio</span>
            </div>
          </div>

          <button
            type="button"
            className="btn btn-sm btn-ghost"
            aria-label={resolvedTheme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            onClick={() => onChangeTheme(resolvedTheme === 'dark' ? 'light' : 'dark')}
          >
            {resolvedTheme === 'dark' ? <Sun size={15} /> : <Moon size={15} />}
          </button>
        </div>

        {error && (
          <div className="banner banner-error" role="alert">
            {error}
          </div>
        )}
        {notice && <div className="banner banner-warn">{notice}</div>}

        {step === 'login' && (
          <form onSubmit={(e) => void handleLogin(e)} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <div>
              <h1 className="card-title" style={{ fontSize: 19 }}>
                Sign in to Open Music Studio
              </h1>
              <p className="page-subtitle">Mandatory TOTP MFA protects every studio session.</p>
            </div>

            <label className="field">
              <span className="field-label">Email</span>
              <input
                type="email"
                className="input"
                autoComplete="username"
                placeholder="admin@studio.local"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </label>

            <label className="field">
              <span className="field-label">Password</span>
              <input
                type="password"
                className="input"
                autoComplete="current-password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </label>

            <button type="submit" className="btn btn-primary" disabled={busy}>
              {busy ? 'Signing in...' : 'Continue'}
            </button>
          </form>
        )}

        {step === 'mfa_enroll' && (
          <form onSubmit={(e) => void handleVerifyEnroll(e)} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <ShieldCheck size={20} color="var(--accent-2)" />
              <h1 className="card-title" style={{ fontSize: 18 }}>
                Enroll Two-Factor Authentication
              </h1>
            </div>
            <p className="page-subtitle" style={{ margin: 0 }}>
              Scan this offline QR code in your authenticator app or enter the Base32 secret manually, then verify with a 6-digit code.
            </p>

            {mfaSetup ? (
              <>
                <div className="qr-box">
                  <OfflineQrCode value={mfaSetup.otpauth_uri} size={184} />
                </div>

                <div className="field">
                  <span className="field-label">Manual Base32 Secret</span>
                  <div
                    className="recovery-code"
                    data-testid="mfa-manual-secret"
                    style={{ textAlign: 'left', wordBreak: 'break-all', padding: '9px 11px' }}
                  >
                    {mfaSetup.secret_manual}
                  </div>
                </div>
              </>
            ) : (
              <div className="banner">Generating authenticator secret...</div>
            )}

            <label className="field">
              <span className="field-label">6-Digit Verification Code</span>
              <input
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                className="input mono"
                placeholder="123456"
                required
                value={enrollCode}
                onChange={(e) => setEnrollCode(e.target.value)}
              />
            </label>

            <button type="submit" className="btn btn-primary" disabled={busy || !mfaSetup}>
              {busy ? 'Verifying...' : 'Verify & Enable MFA'}
            </button>
          </form>
        )}

        {step === 'mfa_recovery_codes' && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <KeyRound size={20} color="var(--accent)" />
              <h1 className="card-title" style={{ fontSize: 18 }}>
                Save Your 10 Recovery Codes
              </h1>
            </div>
            <p className="page-subtitle" style={{ margin: 0 }}>
              These single-use codes are shown <strong>once</strong>. Store them securely in your password manager before entering the studio.
            </p>

            <div className="recovery-grid" data-testid="recovery-codes-list">
              {recoveryCodes.map((code) => (
                <div key={code} className="recovery-code">
                  {code}
                </div>
              ))}
            </div>

            <div style={{ display: 'flex', gap: 8 }}>
              <button type="button" className="btn btn-sm" style={{ flex: 1 }} onClick={() => void handleCopyCodes()}>
                {copied ? <Check size={14} /> : <Copy size={14} />}
                <span>{copied ? 'Copied' : 'Copy All'}</span>
              </button>
              <button type="button" className="btn btn-sm" style={{ flex: 1 }} onClick={handleDownloadCodes}>
                <Download size={14} />
                <span>Download .txt</span>
              </button>
            </div>

            <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={ackSaved}
                onChange={(e) => setAckSaved(e.target.checked)}
              />
              <span>I have safely stored these 10 recovery codes.</span>
            </label>

            <button
              type="button"
              className="btn btn-primary"
              disabled={!ackSaved}
              onClick={() => void onAuthenticated()}
            >
              Enter Studio
            </button>
          </div>
        )}

        {step === 'mfa_verify' && (
          <form onSubmit={(e) => void handleVerifyMfa(e)} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <h1 className="card-title" style={{ fontSize: 18 }}>
              Two-Factor Verification
            </h1>

            <div className="segmented" role="tablist" aria-label="MFA verification method">
              <button
                type="button"
                role="tab"
                aria-selected={verifyTab === 'totp'}
                className={`segmented-btn${verifyTab === 'totp' ? ' is-active' : ''}`}
                onClick={() => setVerifyTab('totp')}
              >
                Authenticator Code
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={verifyTab === 'recovery'}
                className={`segmented-btn${verifyTab === 'recovery' ? ' is-active' : ''}`}
                onClick={() => setVerifyTab('recovery')}
              >
                Recovery Code
              </button>
            </div>

            {verifyTab === 'totp' ? (
              <label className="field">
                <span className="field-label">6-Digit TOTP Code</span>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  className="input mono"
                  placeholder="000000"
                  required
                  value={verifyCode}
                  onChange={(e) => setVerifyCode(e.target.value)}
                />
              </label>
            ) : (
              <label className="field">
                <span className="field-label">Single-Use Recovery Code</span>
                <input
                  type="text"
                  className="input mono"
                  placeholder="XXXX-XXXX-XXXX"
                  required
                  value={recoveryInput}
                  onChange={(e) => setRecoveryInput(e.target.value)}
                />
              </label>
            )}

            <button type="submit" className="btn btn-primary" disabled={busy}>
              {busy ? 'Verifying...' : 'Verify & Unlock Studio'}
            </button>
          </form>
        )}

        {step === 'force_password_change' && (
          <form
            onSubmit={(e) => void handleForcePasswordChange(e)}
            style={{ display: 'flex', flexDirection: 'column', gap: 14 }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <KeyRound size={20} color="var(--accent)" />
              <h1 className="card-title" style={{ fontSize: 18 }}>
                Change Temporary Password
              </h1>
            </div>
            <p className="page-subtitle" style={{ margin: 0 }}>
              {email ? `Signed in as ${email}. ` : ''}
              You must set a new permanent password before entering the studio.
            </p>

            <label className="field">
              <span className="field-label">Current Temporary Password</span>
              <input
                type="password"
                className="input"
                autoComplete="current-password"
                required
                value={currentTempPassword}
                onChange={(e) => setCurrentTempPassword(e.target.value)}
              />
            </label>

            <div className="field">
              <label className="field">
                <span className="field-label">New Password</span>
                <input
                  type="password"
                  className="input"
                  autoComplete="new-password"
                  minLength={12}
                  required
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                />
              </label>
              <span style={{ fontSize: 11.5, color: 'var(--fg-muted)' }}>
                Minimum 12 characters with uppercase, lowercase, and a digit.
              </span>
            </div>

            <label className="field">
              <span className="field-label">Confirm New Password</span>
              <input
                type="password"
                className="input"
                autoComplete="new-password"
                minLength={12}
                required
                value={confirmNewPassword}
                onChange={(e) => setConfirmNewPassword(e.target.value)}
              />
            </label>

            <button type="submit" className="btn btn-primary" disabled={busy}>
              {busy ? 'Updating Password...' : 'Update Password & Continue'}
            </button>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={busy}
              onClick={() => void handleForcePasswordSignOut()}
            >
              Sign Out / Use another account
            </button>
          </form>
        )}
      </div>
    </div>
  );
};
