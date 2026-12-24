import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { SafeMarkdown, sanitizeHref, stripRawHtml } from '../utils/markdown';

describe('SafeMarkdown XSS neutralization & placeholder preservation', () => {
  it('strips raw script/img/iframe tags, inline event handlers, and blocks javascript:/data:/protocol-relative links', () => {
    const malicious = [
      '# Studio Security',
      '<script>window.__pwned = true; alert("xss")</script>',
      '<img src=x onerror="alert(1)" />',
      '<iframe src="https://evil.example"></iframe>',
      'Click [Bad Link](javascript:alert(1)), [Data Link](data:text/html,<script>alert(1)</script>), or [Proto Rel](//evil.example/phish)',
      'Visit [Safe Docs](https://example.org/docs) for details.',
      '',
      '```bash',
      'echo "safe code block"',
      '```',
    ].join('\n');

    const { container } = render(<SafeMarkdown markdown={malicious} />);

    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('iframe')).toBeNull();
    expect(container.innerHTML).not.toContain('onerror');
    expect(container.innerHTML).not.toContain('javascript:');
    expect(container.innerHTML).not.toContain('data:text/html');
    expect(container.innerHTML).not.toContain('//evil.example');

    const safeLink = screen.getByRole('link', { name: 'Safe Docs' });
    expect(safeLink).toHaveAttribute('href', 'https://example.org/docs');
    expect(safeLink).toHaveAttribute('rel', 'noopener noreferrer');
    expect(screen.getByText('Bad Link').tagName).toBe('SPAN');
    expect(screen.getByText('Proto Rel').tagName).toBe('SPAN');
    expect(screen.getByText('echo "safe code block"')).toBeInTheDocument();
  });

  it('preserves documentation angle-bracket placeholders as safe plain text while stripping HTML tags', () => {
    const opsDoc =
      'Configure https://<PUBLIC_WORKER_DOMAIN>/api/worker/* for <user>@<host> and view /api/wiki/<slug>.';
    expect(stripRawHtml(opsDoc)).toBe(opsDoc);

    render(<SafeMarkdown markdown={opsDoc} />);
    expect(screen.getByText(/<PUBLIC_WORKER_DOMAIN>/)).toBeInTheDocument();
    expect(screen.getByText(/<user>@<host>/)).toBeInTheDocument();
    expect(screen.getByText(/\/api\/wiki\/<slug>/)).toBeInTheDocument();
  });

  it('validates allowed URL protocols strictly and rejects protocol-relative URLs', () => {
    expect(sanitizeHref('https://studio.example/help')).toBe('https://studio.example/help');
    expect(sanitizeHref('#section-1')).toBe('#section-1');
    expect(sanitizeHref('/wiki/user-guide')).toBe('/wiki/user-guide');
    expect(sanitizeHref('//evil.example')).toBeNull();
    expect(sanitizeHref('//evil.example/path')).toBeNull();
    expect(sanitizeHref('/\\evil.example')).toBeNull();
    expect(sanitizeHref('javascript:alert(1)')).toBeNull();
    expect(sanitizeHref('vbscript:msgbox(1)')).toBeNull();
    expect(sanitizeHref('data:text/html,hello')).toBeNull();
  });
});
