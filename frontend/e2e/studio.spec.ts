import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { expect, test, type APIRequestContext } from '@playwright/test';

const ADMIN_EMAIL = process.env.OMS_E2E_ADMIN_EMAIL || 'admin@studio.local';
const ADMIN_PASSWORD = process.env.OMS_E2E_ADMIN_PASSWORD || 'StudioAdminPass123!';
const WORKER_TOKEN = process.env.OMS_WORKER_TOKEN || 'test-worker-token-local';
const SCREENSHOT_DIR = process.env.OMS_E2E_SCREENSHOT_DIR || '';

/** Minimal RFC 6238 TOTP generator (Base32 -> HMAC-SHA1 -> 6 digits) for live MFA testing. */
function generateTotp(base32Secret: string, stepOffset = 0): string {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  const cleaned = base32Secret.replace(/[^A-Z2-7]/gi, '').toUpperCase();
  let bits = '';
  for (const ch of cleaned) {
    const idx = alphabet.indexOf(ch);
    if (idx >= 0) bits += idx.toString(2).padStart(5, '0');
  }
  const bytes: number[] = [];
  for (let i = 0; i + 8 <= bits.length; i += 8) {
    bytes.push(Number.parseInt(bits.slice(i, i + 8), 2));
  }
  const key = Buffer.from(bytes);
  const counter = Math.floor(Date.now() / 1000 / 30) + stepOffset;
  const counterBuf = Buffer.alloc(8);
  counterBuf.writeUInt32BE(Math.floor(counter / 0x100000000), 0);
  counterBuf.writeUInt32BE(counter >>> 0, 4);

  const hmac = crypto.createHmac('sha1', key).update(counterBuf).digest();
  const offset = hmac[hmac.length - 1] & 0x0f;
  const binary =
    ((hmac[offset] & 0x7f) << 24) |
    ((hmac[offset + 1] & 0xff) << 16) |
    ((hmac[offset + 2] & 0xff) << 8) |
    (hmac[offset + 3] & 0xff);
  return String(binary % 1_000_000).padStart(6, '0');
}

/** Synthesize a valid tiny 48kHz stereo 16-bit PCM WAV (~2.5s) for mock worker uploads. */
function createTinyWavBuffer(durationSec = 2.5): Buffer {
  const sampleRate = 48000;
  const channels = 2;
  const numFrames = Math.floor(sampleRate * durationSec);
  const dataSize = numFrames * channels * 2;
  const buf = Buffer.alloc(44 + dataSize);
  buf.write('RIFF', 0);
  buf.writeUInt32LE(36 + dataSize, 4);
  buf.write('WAVE', 8);
  buf.write('fmt ', 12);
  buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20);
  buf.writeUInt16LE(channels, 22);
  buf.writeUInt32LE(sampleRate, 24);
  buf.writeUInt32LE(sampleRate * channels * 2, 28);
  buf.writeUInt16LE(channels * 2, 32);
  buf.writeUInt16LE(16, 34);
  buf.write('data', 36);
  buf.writeUInt32LE(dataSize, 40);

  for (let i = 0; i < numFrames; i += 1) {
    const sample = Math.round(Math.sin((2 * Math.PI * 440 * i) / sampleRate) * 6000);
    const pos = 44 + i * 4;
    buf.writeInt16LE(sample, pos);
    buf.writeInt16LE(sample, pos + 2);
  }
  return buf;
}

async function completeNextJobViaMockWorker(request: APIRequestContext, workerId = 'e2e-l4-worker') {
  const authHeaders = { Authorization: `Bearer ${WORKER_TOKEN}` };
  await request.post('/api/worker/heartbeat', {
    headers: authHeaders,
    data: {
      worker_id: workerId,
      gpu_model: 'L4',
      status: 'online',
      vram_used_mb: 6144,
      vram_total_mb: 24576,
      uptime_sec: 120,
      idle_sec: 5,
      estimated_cu_session: 0.42,
    },
  });

  let pollRes = await request.post('/api/worker/poll', {
    headers: authHeaders,
    data: { worker_id: workerId, wait: 5 },
  });
  const deadline = Date.now() + 3000;
  while (pollRes.status() === 204 && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    pollRes = await request.post('/api/worker/poll', {
      headers: authHeaders,
      data: { worker_id: workerId, wait: 1 },
    });
  }
  if (pollRes.status() === 204) return null;
  const job = await pollRes.json();
  const wav = createTinyWavBuffer(3.0);

  if (job.job_type === 'stem_split') {
    for (const stem of ['vocals', 'drums', 'bass', 'other']) {
      const up = await request.put(`/api/worker/jobs/${job.job_id}/artifact/${stem}?worker_id=${workerId}`, {
        headers: { ...authHeaders, 'content-type': 'audio/wav' },
        data: wav,
      });
      expect(up.ok()).toBeTruthy();
    }
  } else {
    const up = await request.put(`/api/worker/jobs/${job.job_id}/artifact/master?worker_id=${workerId}`, {
      headers: { ...authHeaders, 'content-type': 'audio/wav' },
      data: wav,
    });
    expect(up.ok()).toBeTruthy();
  }

  const done = await request.post(`/api/worker/jobs/${job.job_id}/complete`, {
    headers: authHeaders,
    data: {
      worker_id: workerId,
      gpu_infer_ms: 420,
      upload_ms: 60,
      estimated_cu: 0.08,
    },
  });
  expect(done.ok()).toBeTruthy();
  return job;
}

test('Open Music Studio full E2E lifecycle (Auth/MFA Enroll & Verify -> Create & Draft -> Studio -> Batch -> Stats -> Admin -> Wiki -> Theme)', async ({
  page,
  request,
}) => {
  const pageErrors: string[] = [];
  const cspViolations: string[] = [];

  page.on('pageerror', (err) => {
    pageErrors.push(err.message || String(err));
  });
  page.on('console', (msg) => {
    const text = msg.text();
    if (/content security policy|csp|refused to execute inline script/i.test(text)) {
      cspViolations.push(text);
    }
  });

  await page.goto('/');

  // 1. Login & Mandatory TOTP MFA Enrollment (capture Base32 secret + recovery codes for re-login test)
  await page.getByLabel('Email').fill(ADMIN_EMAIL);
  await page.getByLabel('Password').fill(ADMIN_PASSWORD);
  await page.getByRole('button', { name: 'Continue' }).click();

  let enrolledSecret = process.env.OMS_E2E_TOTP_SECRET || '';
  let recoveryCodes: string[] = [];

  const secretEl = page.getByTestId('mfa-manual-secret');
  const needsEnroll = await secretEl
    .waitFor({ state: 'visible', timeout: 8000 })
    .then(() => true)
    .catch(() => false);

  if (needsEnroll) {
    enrolledSecret = (await secretEl.textContent())?.trim() || '';
    expect(enrolledSecret.length).toBeGreaterThanOrEqual(16);
    const code = generateTotp(enrolledSecret, 0);
    await page.getByLabel('6-Digit Verification Code').fill(code);
    await page.getByRole('button', { name: 'Verify & Enable MFA' }).click();

    const codesContainer = page.getByTestId('recovery-codes-list');
    await expect(codesContainer).toBeVisible();
    recoveryCodes = (await codesContainer.locator('.recovery-code').allTextContents())
      .map((s) => s.trim())
      .filter(Boolean);
    expect(recoveryCodes.length).toBe(10);

    await page.getByRole('checkbox').check();
    await page.getByRole('button', { name: 'Enter Studio' }).click();
  } else {
    // Returning enrolled user: complete MFA verification if prompted
    const verifyTotpInput = page.getByLabel('6-Digit TOTP Code');
    const needsVerify = await verifyTotpInput
      .waitFor({ state: 'visible', timeout: 3000 })
      .then(() => true)
      .catch(() => false);
    if (needsVerify && enrolledSecret) {
      await verifyTotpInput.fill(generateTotp(enrolledSecret, 0));
      await page.getByRole('button', { name: 'Verify & Unlock Studio' }).click();
    }
  }

  await expect(page.getByRole('heading', { name: 'Create' })).toBeVisible();

  // 2. Create Composer + Draft Auto-Save + Reload Auto-Resume
  await page.getByRole('tab', { name: 'Custom' }).click();
  await page.getByRole('button', { name: '[Verse]' }).click();
  await page.getByLabel(/Lyrics/i).fill('[Verse]\nWarm analog synth pads under studio rain');
  await page.getByLabel('Style of Music').fill('modern studio electronic, warm analog bass');
  await expect(page.getByTestId('draft-save-indicator')).toHaveText('Draft Saved', { timeout: 8000 });

  await page.reload();
  await expect(page.getByLabel(/Lyrics/i)).toHaveValue(/Warm analog synth pads/);

  await page.getByLabel('Track Title (optional)').fill('E2E Synth Test');
  await page.getByRole('button', { name: /Generate Track/i }).click();
  await expect(page.getByText(/Enqueued 1 generation job/i)).toBeVisible();

  // 3. Complete track via Mock Worker & verify it appears
  const claimed = await completeNextJobViaMockWorker(request);
  expect(claimed?.job_type).toBe('text2music');
  await page.reload();
  await expect(page.getByText('E2E Synth Test').first()).toBeVisible();

  const navButton = (label: string) =>
    page.getByLabel('Primary studio navigation').getByRole('navigation').getByRole('button', { name: label, exact: true });

  // 4. Studio: Waveform, Repaint -> Commit Candidate, and 4-Stem Mix State
  await navButton('Studio').click();
  await expect(page.getByRole('heading', { name: 'Studio', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Submit Replace Section', exact: true }).click();
  const repaintJob = await completeNextJobViaMockWorker(request);
  expect(repaintJob?.job_type).toBe('repaint');

  // Re-open Studio to load the completed candidate track cleanly
  await navButton('Library').click();
  await navButton('Studio').click();

  const candidateBar = page.getByTestId('candidate-ab-bar');
  const hasCandidate = await candidateBar
    .waitFor({ state: 'visible', timeout: 8000 })
    .then(() => true)
    .catch(() => false);
  expect(hasCandidate).toBe(true);
  await page.getByRole('button', { name: 'Commit Candidate', exact: true }).click();
  await expect(page.getByText(/Committed/i)).toBeVisible();
  await expect(page.getByRole('heading', { name: 'E2E Synth Test (Repaint)' })).toBeVisible();

  await page.getByRole('button', { name: /Separate 4 Stems/i }).click();
  const stemJob = await completeNextJobViaMockWorker(request);
  expect(stemJob?.job_type).toBe('stem_split');

  // Reload Studio to verify 4 stem lanes + capture visual verification screenshots (Light + Dark)
  await navButton('Library').click();
  await navButton('Studio').click();
  await expect(page.getByTestId('stem-lane-vocals')).toBeVisible();
  await page.getByRole('button', { name: 'Save Mix State', exact: true }).click();
  await expect(page.getByText(/Stem mix state saved/i)).toBeVisible();

  if (SCREENSHOT_DIR) {
    fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });
    await page.locator('main.main-stage').evaluate((el) => {
      el.scrollTop = 0;
    });
    await page.getByRole('button', { name: 'Light', exact: true }).click();
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light');
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, 'studio-light.png'), fullPage: false });

    await page.getByRole('button', { name: 'Dark', exact: true }).click();
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, 'studio-dark.png'), fullPage: false });
  }

  // 5. Batch Queue
  await navButton('Batch Queue').click();
  await expect(page.getByRole('heading', { name: 'Batch Queue', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Submit Batch Queue', exact: true }).click();
  await expect(page.getByText(/Created batch/i)).toBeVisible();

  // 6. Stats & Usage
  await navButton('Stats & Usage').click();
  await expect(page.getByRole('heading', { name: 'Stats & Usage', exact: true })).toBeVisible();
  await expect(page.getByText(/API Latency/i)).toBeVisible();

  // 7. Admin: Housekeeping Dry-Run -> Native <dialog> -> Execute Cleanup & Audit Verify
  await navButton('Admin').click();
  await expect(page.getByRole('heading', { name: 'Admin Control Center', exact: true })).toBeVisible();
  await page.getByRole('tab', { name: 'Housekeeping & Retention', exact: true }).click();
  await page.getByRole('button', { name: 'Preview Cleanup (Dry Run)', exact: true }).click();
  await expect(page.getByText('Confirm Housekeeping Cleanup')).toBeVisible();
  await page.getByRole('button', { name: 'Confirm & Execute Cleanup', exact: true }).click();
  await expect(page.getByText(/Housekeeping completed/i)).toBeVisible();

  await page.getByRole('tab', { name: 'Audit Log', exact: true }).click();
  await page.getByRole('button', { name: 'Verify Hash Chain', exact: true }).click();
  await expect(page.getByTestId('audit-verify-result')).toContainText(/Hash chain intact/i);

  // 8. Wiki
  await navButton('Help & Ops Wiki').click();
  await expect(page.getByRole('heading', { name: 'Help & Ops Wiki', exact: true })).toBeVisible();

  // 9. Light / Dark Theme Toggle Persistence
  await page.getByRole('button', { name: 'Dark', exact: true }).click();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');

  // 10. Subsequent MFA Verification Flows (TOTP + Single-Use Recovery Code)
  if (enrolledSecret) {
    // 10a. Logout -> Login -> TOTP Verify (stepOffset=+1 avoids RFC 6238 same-step replay rejection)
    await page.getByRole('button', { name: 'User menu' }).click();
    await page.getByRole('button', { name: 'Log Out' }).click();
    await expect(page.getByRole('heading', { name: /Sign in to Open Music Studio/i })).toBeVisible();

    await page.getByLabel('Email').fill(ADMIN_EMAIL);
    await page.getByLabel('Password').fill(ADMIN_PASSWORD);
    await page.getByRole('button', { name: 'Continue' }).click();

    const verifyTotpInput = page.getByLabel('6-Digit TOTP Code');
    await expect(verifyTotpInput).toBeVisible();
    await verifyTotpInput.fill(generateTotp(enrolledSecret, 1));
    await page.getByRole('button', { name: 'Verify & Unlock Studio' }).click();
    await expect(page.getByRole('heading', { name: 'Create' })).toBeVisible();

    // 10b. Logout -> Login -> Single-Use Recovery Code Verify
    if (recoveryCodes.length > 0) {
      await page.getByRole('button', { name: 'User menu' }).click();
      await page.getByRole('button', { name: 'Log Out' }).click();
      await expect(page.getByRole('heading', { name: /Sign in to Open Music Studio/i })).toBeVisible();

      await page.getByLabel('Email').fill(ADMIN_EMAIL);
      await page.getByLabel('Password').fill(ADMIN_PASSWORD);
      await page.getByRole('button', { name: 'Continue' }).click();

      await page.getByRole('tab', { name: 'Recovery Code' }).click();
      await page.getByLabel('Single-Use Recovery Code').fill(recoveryCodes[0]);
      await page.getByRole('button', { name: 'Verify & Unlock Studio' }).click();
      await expect(page.getByRole('heading', { name: 'Create' })).toBeVisible();
    }
  }

  expect(cspViolations, `Unexpected CSP violations: ${cspViolations.join('; ')}`).toEqual([]);
  expect(pageErrors, `Unexpected uncaught page errors: ${pageErrors.join('; ')}`).toEqual([]);
});
