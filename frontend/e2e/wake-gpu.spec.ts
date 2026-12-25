import crypto from 'node:crypto';
import { expect, test, type APIRequestContext, type Page } from '@playwright/test';

const ADMIN_PASSWORD = process.env.OMS_E2E_ADMIN_PASSWORD || 'StudioAdminPass123!';
const USER_PASSWORD = process.env.OMS_E2E_USER_PASSWORD || 'StudioUserPass123!';
const WAKE_STUB_URL = process.env.OMS_WAKE_STUB_URL || '';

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

async function loginAndUnlock(page: Page, email: string, password: string): Promise<string> {
  await page.goto('/');
  await page.getByLabel('Email').fill(email);
  await page.getByLabel('Password').fill(password);
  await page.getByRole('button', { name: 'Continue' }).click();

  const secretEl = page.getByTestId('mfa-manual-secret');
  const needsEnroll = await secretEl
    .waitFor({ state: 'visible', timeout: 8000 })
    .then(() => true)
    .catch(() => false);

  let secret = '';
  if (needsEnroll) {
    secret = (await secretEl.textContent())?.trim() || '';
    expect(secret.length).toBeGreaterThanOrEqual(16);
    await page.getByLabel('6-Digit Verification Code').fill(generateTotp(secret, 0));
    await page.getByRole('button', { name: 'Verify & Enable MFA' }).click();
    await expect(page.getByTestId('recovery-codes-list')).toBeVisible();
    await page.getByRole('checkbox').check();
    await page.getByRole('button', { name: 'Enter Studio' }).click();
  }
  await expect(page.getByRole('heading', { name: 'Create' })).toBeVisible();
  return secret;
}

async function setStubMode(request: APIRequestContext, statusCode: number): Promise<number> {
  const res = await request.post(`${WAKE_STUB_URL}/control`, {
    data: { status_code: statusCode, reset_count: false },
  });
  expect(res.ok()).toBe(true);
  const body = (await res.json()) as { calls: number };
  return body.calls;
}

test.describe('Wake GPU button E2E (real backend + stubbed webhook)', () => {
  test('admin wakes GPU, sees waking banner, handles failure/dismiss, and non-admin cannot see button', async ({
    page,
    request,
    browser,
  }, testInfo) => {
    test.skip(!WAKE_STUB_URL, 'OMS_WAKE_STUB_URL is required for real-backend wake webhook E2E');

    const proj = testInfo.project.name;
    const adminEmail = `wake-admin-${proj}@studio.local`;
    const userEmail = `wake-user-${proj}@studio.local`;

    // 1. Admin failure path first (keeps cooldown clean via failure release)
    const callsBeforeFail = await setStubMode(request, 500);
    await loginAndUnlock(page, adminEmail, ADMIN_PASSWORD);

    const wakeBtn = page.getByTestId('wake-gpu-btn');
    await expect(wakeBtn).toBeVisible();
    await wakeBtn.click();

    await expect(page.getByTestId('gpu-wake-failed-banner')).toBeVisible();
    await expect(page.getByTestId('gpu-wake-failed-banner')).toContainText(
      'Check open-music-studio-app server logs',
    );
    await expect.poll(async () => {
      const st = await (await request.get(`${WAKE_STUB_URL}/control`)).json();
      return st.calls;
    }).toBeGreaterThan(callsBeforeFail);

    // Verify Retry Wake GPU button appears inside failure banner, test direct retry -> waking
    const retryBtn = page.getByTestId('retry-wake-gpu-btn');
    await expect(retryBtn).toBeVisible();
    await expect(page.getByTestId('gpu-wake-failed-banner').locator('[data-testid="retry-wake-gpu-btn"]')).toBeVisible();

    // Dismiss clears the error banner and keeps Wake GPU available for retry
    await page.getByRole('button', { name: /dismiss gpu wake error/i }).click();
    await expect(page.getByTestId('gpu-wake-failed-banner')).toBeHidden();
    await expect(wakeBtn).toBeVisible();

    // Trigger failure again and recover directly via Retry Wake GPU inside the banner
    await wakeBtn.click();
    await expect(page.getByTestId('gpu-wake-failed-banner')).toBeVisible();
    const callsBeforeOk = await setStubMode(request, 202);
    await page.getByTestId('retry-wake-gpu-btn').click();
    await expect(page.getByTestId('gpu-waking-banner')).toBeVisible();
    await expect(page.getByTestId('wake-gpu-btn')).toBeHidden();
    await expect.poll(async () => {
      const st = await (await request.get(`${WAKE_STUB_URL}/control`)).json();
      return st.calls;
    }).toBeGreaterThan(callsBeforeOk);

    // 3. Non-admin RBAC check in a fresh browser context
    const userCtx = await browser.newContext();
    try {
      const userPage = await userCtx.newPage();
      await loginAndUnlock(userPage, userEmail, USER_PASSWORD);
      await expect(userPage.getByTestId('wake-gpu-btn')).toBeHidden();
      await expect(userPage.getByTestId('retry-wake-gpu-btn')).toBeHidden();
      // Even a direct POST by a non-admin returns 403
      const forbidden = await userPage.request.post('/api/worker-control/wake');
      expect(forbidden.status()).toBe(403);
    } finally {
      await userCtx.close();
    }
  });
});
