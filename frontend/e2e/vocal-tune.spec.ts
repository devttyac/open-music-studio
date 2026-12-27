import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { expect, test, type APIRequestContext, type Page } from '@playwright/test';

const ADMIN_EMAIL = process.env.OMS_E2E_ADMIN_EMAIL || 'admin@studio.local';
const ADMIN_PASSWORD = process.env.OMS_E2E_ADMIN_PASSWORD || 'StudioAdminPass123!';
const WORKER_TOKEN = process.env.OMS_WORKER_TOKEN || 'test-worker-token-local';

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

function getTotpCachePath(baseURL: string): string {
  const hash = crypto
    .createHash('sha256')
    .update(`${baseURL}:${ADMIN_EMAIL}`)
    .digest('hex')
    .slice(0, 16);
  return path.join(os.tmpdir(), `oms-e2e-totp-${hash}.json`);
}

function createHarmonicWavBuffer(freqHz = 425, durationSec = 1.5): Buffer {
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
    const t = i / sampleRate;
    const raw =
      0.65 * Math.sin(2 * Math.PI * freqHz * t) +
      0.25 * Math.sin(2 * Math.PI * freqHz * 2 * t) +
      0.1 * Math.sin(2 * Math.PI * freqHz * 3 * t);
    const sample = Math.round(raw * 12000);
    const pos = 44 + i * 4;
    buf.writeInt16LE(sample, pos);
    buf.writeInt16LE(sample, pos + 2);
  }
  return buf;
}

async function completeNextJobViaMockWorker(request: APIRequestContext, workerId = 'e2e-vt-worker') {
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
      estimated_cu_session: 0.1,
    },
  });

  let pollRes = await request.post('/api/worker/poll', {
    headers: authHeaders,
    data: { worker_id: workerId, wait: 5 },
  });
  const deadline = Date.now() + 4000;
  while (pollRes.status() === 204 && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    pollRes = await request.post('/api/worker/poll', {
      headers: authHeaders,
      data: { worker_id: workerId, wait: 1 },
    });
  }
  if (pollRes.status() === 204) return null;
  const job = await pollRes.json();
  const wav = createHarmonicWavBuffer(425, 1.5);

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
      gpu_infer_ms: 250,
      upload_ms: 35,
      estimated_cu: 0.04,
    },
  });
  expect(done.ok()).toBeTruthy();
  return job;
}

async function loginAndUnlock(page: Page, baseURL: string): Promise<void> {
  await page.goto('/');
  await page.getByLabel('Email').fill(ADMIN_EMAIL);
  await page.getByLabel('Password').fill(ADMIN_PASSWORD);
  await page.getByRole('button', { name: 'Continue' }).click();

  const cachePath = getTotpCachePath(baseURL);
  let enrolledSecret = process.env.OMS_E2E_TOTP_SECRET || '';
  let lastUsedStep = 0;
  if (fs.existsSync(cachePath)) {
    try {
      const parsed = JSON.parse(fs.readFileSync(cachePath, 'utf-8')) as {
        secret?: string;
        lastUsedStep?: number;
      };
      if (!enrolledSecret) enrolledSecret = parsed.secret || '';
      lastUsedStep = parsed.lastUsedStep || 0;
    } catch {
      lastUsedStep = 0;
    }
  }

  const secretEl = page.getByTestId('mfa-manual-secret');
  const needsEnroll = await secretEl
    .waitFor({ state: 'visible', timeout: 8000 })
    .then(() => true)
    .catch(() => false);

  if (needsEnroll) {
    enrolledSecret = (await secretEl.textContent())?.trim() || '';
    expect(enrolledSecret.length).toBeGreaterThanOrEqual(16);
    const curStep = Math.floor(Date.now() / 1000 / 30);
    fs.writeFileSync(
      cachePath,
      JSON.stringify({ secret: enrolledSecret, lastUsedStep: curStep }),
      { mode: 0o600 },
    );

    await page.getByLabel('6-Digit Verification Code').fill(generateTotp(enrolledSecret, 0));
    await page.getByRole('button', { name: 'Verify & Enable MFA' }).click();
    await expect(page.getByTestId('recovery-codes-list')).toBeVisible();
    await page.getByRole('checkbox').check();
    await page.getByRole('button', { name: 'Enter Studio' }).click();
  } else {
    const verifyTotpInput = page.getByLabel('6-Digit TOTP Code');
    const needsVerify = await verifyTotpInput
      .waitFor({ state: 'visible', timeout: 4000 })
      .then(() => true)
      .catch(() => false);
    if (needsVerify) {
      expect(enrolledSecret.length).toBeGreaterThanOrEqual(16);
      const curStep = Math.floor(Date.now() / 1000 / 30);
      const stepOffset = curStep <= lastUsedStep ? lastUsedStep - curStep + 1 : 0;
      fs.writeFileSync(
        cachePath,
        JSON.stringify({ secret: enrolledSecret, lastUsedStep: curStep + stepOffset }),
        { mode: 0o600 },
      );
      await verifyTotpInput.fill(generateTotp(enrolledSecret, stepOffset));
      await page.getByRole('button', { name: 'Verify & Unlock Studio' }).click();
    }
  }

  await expect(page.getByRole('heading', { name: 'Create' })).toBeVisible();
}

test('Vocal Tune E2E: Studio (409 STEMS_REQUIRED, direct full-track, A/B commit, 4-stem remix discard) & Seeds & Voices', async ({
  page,
  request,
}, testInfo) => {
  const pageErrors: string[] = [];
  const cspViolations: string[] = [];
  page.on('pageerror', (err) => pageErrors.push(err.message || String(err)));
  page.on('console', (msg) => {
    const text = msg.text();
    if (/content security policy|csp|refused to execute inline script/i.test(text)) {
      cspViolations.push(text);
    }
  });

  const baseURL = testInfo.project.use.baseURL || 'http://127.0.0.1:8000';
  await loginAndUnlock(page, baseURL);

  const projTag = testInfo.project.name;
  const trackTitle = `E2E Vocal Tune ${projTag}`;

  // 1. Create a track via Create -> Mock Worker
  await page.getByRole('tab', { name: 'Simple' }).click();
  await page.getByLabel('Song Description').fill('Clean solo vocal melody for pitch correction');
  await page.getByLabel('Track Title (optional)').fill(trackTitle);
  await page.getByRole('button', { name: /Generate Track/i }).click();
  await expect(page.getByText(/Enqueued 1 generation job/i)).toBeVisible();

  const genJob = await completeNextJobViaMockWorker(request);
  expect(genJob?.job_type).toBe('text2music');
  await page.reload();
  await expect(page.getByText(trackTitle).first()).toBeVisible();

  const navButton = (label: string) =>
    page
      .getByLabel('Primary studio navigation')
      .getByRole('navigation')
      .getByRole('button', { name: label, exact: true });

  // 2. Studio: Vocal Tune without stems -> 409 STEMS_REQUIRED -> opt into Direct Full-Track Tuning -> A/B Commit
  await navButton('Studio').click();
  await expect(page.getByRole('heading', { name: 'Studio', exact: true })).toBeVisible();

  // Select our newly generated track explicitly
  const trackSelect = page.getByLabel('Select track for Studio');
  const targetOption = await trackSelect
    .locator('option', { hasText: trackTitle })
    .first()
    .getAttribute('value');
  expect(targetOption).toBeTruthy();
  await trackSelect.selectOption(targetOption!);

  const vtPanel = page.getByTestId('studio-vocal-tune-panel');
  await expect(vtPanel).toBeVisible();
  await expect(vtPanel).toContainText('No Stems Yet');

  // First click without stems or direct opt-in triggers 409 STEMS_REQUIRED guidance
  await page.getByTestId('studio-vocal-tune-submit').click();
  await expect(page.getByRole('alert')).toContainText('STEMS_REQUIRED');

  // Enable Direct Full-Track Tuning, select C Major, and run Vocal Tune
  await page.getByLabel('Direct Full-Track Tuning').check();
  await page.getByLabel('Vocal Tune Key').selectOption('C');
  await page.getByLabel('Vocal Tune Scale').selectOption('Major');
  await page.getByTestId('studio-vocal-tune-submit').click();

  const abBar = page.getByTestId('candidate-ab-bar');
  await expect(abBar).toBeVisible({ timeout: 15_000 });
  await expect(abBar).toContainText('Vocal Tune Candidate Ready:');
  await expect(abBar).toContainText('C Major');

  await page.getByRole('button', { name: 'B · Candidate' }).click();
  await page.getByRole('button', { name: 'Commit Candidate', exact: true }).click();
  await expect(page.getByText(/Committed/i)).toBeVisible();
  await expect(page.getByRole('heading', { name: `${trackTitle} (Tuned)` })).toBeVisible();
  await expect(page.getByTestId('ai-provenance-badge')).toHaveText('DSP · Vocal Tune');

  // 3. 4-Stem separation -> Vocals Stem + 4-Stem Remix -> Vocal Tune -> Discard Candidate
  await page.getByRole('button', { name: /Separate 4 Stems/i }).click();
  const stemJob = await completeNextJobViaMockWorker(request);
  expect(stemJob?.job_type).toBe('stem_split');

  await navButton('Library').click();
  await navButton('Studio').click();
  await expect(vtPanel).toContainText('Vocals Stem + 4-Stem Remix');
  await expect(page.getByLabel('Direct Full-Track Tuning')).toBeHidden();

  await page.getByLabel('Vocal Tune Scale').selectOption('Dorian');
  await page.getByTestId('studio-vocal-tune-submit').click();
  await expect(abBar).toBeVisible({ timeout: 15_000 });
  await expect(abBar).toContainText('Dorian');

  await page.getByRole('button', { name: 'Discard Candidate', exact: true }).click();
  await expect(abBar).toBeHidden();
  await expect(page.getByText(/Vocal Tune candidate discarded/i)).toBeVisible();

  // 4. Seeds & Voices: upload WAV -> inline Tune -> Preview -> Use as Cover Seed
  await navButton('Seeds & Voices').click();
  await expect(page.getByRole('heading', { name: 'Seeds & Voices' })).toBeVisible();

  const rawSeedTitle = `E2E Raw Seed ${projTag}`;
  const tunedSeedTitle = `E2E Tuned Seed ${projTag}`;
  await page.getByPlaceholder('Acoustic Guitar Hook').fill(rawSeedTitle);
  await page.locator('input[type="file"]').setInputFiles({
    name: 'raw-vocal.wav',
    mimeType: 'audio/wav',
    buffer: createHarmonicWavBuffer(425, 1.2),
  });
  await page.getByRole('button', { name: 'Upload Audio Seed' }).click();
  await expect(page.getByText(/Audio seed uploaded/i)).toBeVisible();

  await page.getByRole('button', { name: `Vocal Tune ${rawSeedTitle}` }).click();
  const seedTunePanel = page.locator('[data-testid^="seed-vocal-tune-panel-"]').first();
  await expect(seedTunePanel).toBeVisible();
  await seedTunePanel.getByLabel('Seed Vocal Tune Scale').selectOption('Minor');
  await seedTunePanel.getByLabel('Tuned Seed Title').fill(tunedSeedTitle);
  await seedTunePanel.getByRole('button', { name: 'Create Tuned Seed' }).click();

  await expect(page.getByText(new RegExp(`Created tuned seed "${tunedSeedTitle}"`, 'i'))).toBeVisible({
    timeout: 15_000,
  });

  // Preview audio element opened automatically for the tuned seed
  await expect(page.locator('table.data-table audio')).toBeVisible();

  // Click Use as Cover Seed on the tuned seed row -> redirects to Create with seed selected
  const tunedRow = page.locator('table.data-table tbody tr', { hasText: tunedSeedTitle }).first();
  await tunedRow.getByRole('button', { name: 'Use as Cover Seed' }).click();
  await expect(page.getByRole('heading', { name: 'Create' })).toBeVisible();
  await expect(page.locator('#composer-cover-seed option:checked')).toContainText(tunedSeedTitle);

  expect(cspViolations, `Unexpected CSP violations: ${cspViolations.join('; ')}`).toEqual([]);
  expect(pageErrors, `Unexpected page errors: ${pageErrors.join('; ')}`).toEqual([]);
});
