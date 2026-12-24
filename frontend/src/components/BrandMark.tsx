/** Concept B — Harmonic Monolith brand mark matching `/brand/logo-mark.svg`. */

import React from 'react';

export interface BrandMarkProps {
  size?: number;
}

export const BrandMark: React.FC<BrandMarkProps> = ({ size = 28 }) => (
  <svg
    viewBox="0 0 64 64"
    width={size}
    height={size}
    fill="none"
    role="img"
    aria-label="Open Music Studio"
    style={{ flexShrink: 0 }}
  >
    <rect x="10.25" y="25" width="7.5" height="23" rx="3.2" fill="currentColor" />
    <rect x="22.25" y="14" width="7.5" height="34" rx="3.2" fill="var(--brand-hero)" />
    <rect x="34.25" y="29" width="7.5" height="19" rx="3.2" fill="currentColor" />
    <rect x="46.25" y="33" width="7.5" height="15" rx="3.2" fill="currentColor" />
    <circle cx="50" cy="19.5" r="3.75" fill="var(--brand-dot)" />
  </svg>
);
