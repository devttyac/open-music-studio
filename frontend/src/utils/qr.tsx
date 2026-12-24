/** Offline synchronous React SVG QR code generator (zero network calls, zero raw HTML injection). */

import React, { useMemo } from 'react';
import QRCode from 'qrcode';

export interface OfflineQrCodeProps {
  value: string;
  size?: number;
  label?: string;
}

export const OfflineQrCode: React.FC<OfflineQrCodeProps> = ({
  value,
  size = 188,
  label = 'Authenticator TOTP QR code',
}) => {
  const matrix = useMemo(() => {
    const qr = QRCode.create(value, { errorCorrectionLevel: 'M' });
    const count = qr.modules.size;
    const cells: Array<{ x: number; y: number }> = [];
    for (let y = 0; y < count; y += 1) {
      for (let x = 0; x < count; x += 1) {
        if (qr.modules.get(x, y)) {
          cells.push({ x, y });
        }
      }
    }
    return { count, cells };
  }, [value]);

  const quiet = 2;
  const viewSize = matrix.count + quiet * 2;

  return (
    <svg
      role="img"
      aria-label={label}
      width={size}
      height={size}
      viewBox={`0 0 ${viewSize} ${viewSize}`}
      shapeRendering="crispEdges"
    >
      <rect width={viewSize} height={viewSize} fill="#ffffff" />
      {matrix.cells.map((cell) => (
        <rect
          key={`${cell.x}-${cell.y}`}
          x={cell.x + quiet}
          y={cell.y + quiet}
          width={1}
          height={1}
          fill="#181614"
        />
      ))}
    </svg>
  );
};
