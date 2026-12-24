/** Theme preference manager supporting Light / Dark / System with cross-tab sync and <meta name="color-scheme">. */

export type ThemePreference = 'light' | 'dark' | 'system';
export type ResolvedTheme = 'light' | 'dark';

export const THEME_STORAGE_KEY = 'oms-color-scheme';

export function getStoredThemePreference(): ThemePreference {
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === 'light' || raw === 'dark' || raw === 'system') {
      return raw;
    }
  } catch {
    // Storage unavailable (e.g., restricted context)
  }
  return 'system';
}

export function resolveTheme(pref: ThemePreference): ResolvedTheme {
  if (pref === 'light' || pref === 'dark') {
    return pref;
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  return 'light';
}

export function applyThemePreference(pref: ThemePreference, persist = true): ResolvedTheme {
  const resolved = resolveTheme(pref);
  if (typeof document !== 'undefined') {
    document.documentElement.dataset.theme = resolved;
    const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', pref === 'system' ? 'light dark' : pref);
    }
  }
  if (persist) {
    try {
      if (pref === 'system') {
        window.localStorage.removeItem(THEME_STORAGE_KEY);
      } else {
        window.localStorage.setItem(THEME_STORAGE_KEY, pref);
      }
    } catch {
      // Ignore storage quota / privacy errors
    }
  }
  return resolved;
}

export function subscribeThemeChanges(onChange: (pref: ThemePreference, resolved: ResolvedTheme) => void): () => void {
  const handleStorage = (event: StorageEvent) => {
    if (event.key !== null && event.key !== THEME_STORAGE_KEY) return;
    const pref = getStoredThemePreference();
    const resolved = applyThemePreference(pref, false);
    onChange(pref, resolved);
  };

  const mediaQuery =
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-color-scheme: dark)')
      : null;

  const handleMedia = () => {
    const pref = getStoredThemePreference();
    if (pref === 'system') {
      const resolved = applyThemePreference('system', false);
      onChange('system', resolved);
    }
  };

  window.addEventListener('storage', handleStorage);
  mediaQuery?.addEventListener('change', handleMedia);

  return () => {
    window.removeEventListener('storage', handleStorage);
    mediaQuery?.removeEventListener('change', handleMedia);
  };
}
