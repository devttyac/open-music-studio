import fs from 'node:fs';
import path from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  THEME_STORAGE_KEY,
  applyThemePreference,
  getStoredThemePreference,
  subscribeThemeChanges,
} from '../utils/theme';

describe('Style 6 theme manager & CSP-safe theme bootstrap', () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.head.innerHTML = '<meta name="color-scheme" content="light dark" />';
    delete document.documentElement.dataset.theme;
  });

  it('persists explicit dark and light themes and updates meta color-scheme', () => {
    const resolvedDark = applyThemePreference('dark', true);
    expect(resolvedDark).toBe('dark');
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute('content')).toBe('dark');
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe('dark');
    expect(getStoredThemePreference()).toBe('dark');

    const resolvedLight = applyThemePreference('light', true);
    expect(resolvedLight).toBe('light');
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute('content')).toBe('light');
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe('light');
  });

  it('clears storage and restores light dark meta when set to system', () => {
    applyThemePreference('dark', true);
    applyThemePreference('system', true);
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBeNull();
    expect(document.querySelector('meta[name="color-scheme"]')?.getAttribute('content')).toBe('light dark');
  });

  it('syncs theme updates across tabs via storage event', () => {
    const onChange = vi.fn();
    const unsub = subscribeThemeChanges(onChange);

    window.localStorage.setItem(THEME_STORAGE_KEY, 'dark');
    window.dispatchEvent(new StorageEvent('storage', { key: THEME_STORAGE_KEY, newValue: 'dark' }));

    expect(onChange).toHaveBeenCalledWith('dark', 'dark');
    expect(document.documentElement.dataset.theme).toBe('dark');
    unsub();
  });

  it('loads theme initializer from external /theme-init.js with zero inline <script> blocks in index.html', () => {
    const root = path.resolve(__dirname, '..', '..');
    const html = fs.readFileSync(path.join(root, 'index.html'), 'utf-8');
    const initScript = fs.readFileSync(path.join(root, 'public', 'theme-init.js'), 'utf-8');

    expect(html).toContain('<script src="/theme-init.js"></script>');
    expect(initScript).toContain("localStorage.getItem('oms-color-scheme')");
    // Ensure every <script> tag in index.html has a src attribute (zero inline scripts for strict CSP)
    const scriptTags = html.match(/<script\b[^>]*>[\s\S]*?<\/script>/gi) || [];
    expect(scriptTags.length).toBeGreaterThanOrEqual(2);
    for (const tag of scriptTags) {
      expect(tag).toMatch(/<script\b[^>]*\bsrc="/i);
      const inner = tag.replace(/^<script\b[^>]*>/i, '').replace(/<\/script>$/i, '').trim();
      expect(inner).toBe('');
    }
  });
});
