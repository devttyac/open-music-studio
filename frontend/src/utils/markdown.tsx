/** Pure-React safe Markdown renderer (zero raw HTML injection; strips/neutralizes all raw HTML & scriptable URIs). */

import React from 'react';
import { slugifyHeading } from './format';

const SAFE_URL_PROTOCOLS = new Set(['http:', 'https:', 'mailto:']);

export function sanitizeHref(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  // Block protocol-relative URLs (e.g., //evil.example or /\evil.example)
  if (trimmed.startsWith('//') || trimmed.startsWith('/\\')) {
    return null;
  }
  if (trimmed.startsWith('#') || trimmed.startsWith('/')) {
    return trimmed;
  }
  try {
    const parsed = new URL(trimmed);
    if (SAFE_URL_PROTOCOLS.has(parsed.protocol.toLowerCase())) {
      return parsed.href;
    }
    return null;
  } catch {
    return null;
  }
}

const KNOWN_HTML_TAGS = new Set([
  'a', 'abbr', 'address', 'area', 'article', 'aside', 'audio', 'b', 'base', 'bdi', 'bdo',
  'blockquote', 'body', 'br', 'button', 'canvas', 'caption', 'cite', 'code', 'col', 'colgroup',
  'data', 'datalist', 'dd', 'del', 'details', 'dfn', 'dialog', 'div', 'dl', 'dt', 'em', 'embed',
  'fieldset', 'figcaption', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'head', 'header', 'hr', 'html', 'i', 'iframe', 'img', 'input', 'ins', 'kbd', 'label', 'legend',
  'li', 'link', 'main', 'map', 'mark', 'math', 'menu', 'meta', 'meter', 'nav', 'noscript',
  'object', 'ol', 'optgroup', 'option', 'output', 'p', 'param', 'picture', 'pre', 'progress',
  'q', 'rp', 'rt', 'ruby', 's', 'samp', 'script', 'section', 'select', 'slot', 'small', 'source',
  'span', 'strong', 'style', 'sub', 'summary', 'sup', 'svg', 'table', 'tbody', 'td', 'template',
  'textarea', 'tfoot', 'th', 'thead', 'time', 'title', 'tr', 'track', 'u', 'ul', 'var', 'video',
  'wbr',
]);

/**
 * Strip genuine HTML tags, script/style blocks, and attribute-bearing tags while preserving
 * documentation angle-bracket placeholders (e.g. `<PUBLIC_WORKER_DOMAIN>`, `<user>`, `<host>`, `<slug>`)
 * as safe plain React text nodes.
 */
export function stripRawHtml(input: string): string {
  const withoutBlocks = input
    .replace(/<\s*script[^>]*>[\s\S]*?<\s*\/\s*script\s*>/gi, '')
    .replace(/<\s*style[^>]*>[\s\S]*?<\s*\/\s*style\s*>/gi, '');

  return withoutBlocks.replace(/<\/?([a-z][a-z0-9-]*)(\s+[^>]*)?\/?>/gi, (match, tagName: string, attrs?: string) => {
    const lower = tagName.toLowerCase();
    // Strip known HTML tags or any tag carrying attributes (e.g. onerror=..., src=...)
    if (KNOWN_HTML_TAGS.has(lower) || (attrs && /[=\s"']/.test(attrs))) {
      return '';
    }
    return match;
  });
}

function renderInline(text: string, keyPrefix: string): React.ReactNode[] {
  const cleaned = stripRawHtml(text);
  const nodes: React.ReactNode[] = [];
  // Matches: `code`, **bold**, *italic*, [label](url)
  const tokenRe = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|\[[^\]]+\]\([^)]+\))/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = tokenRe.exec(cleaned)) !== null) {
    if (match.index > lastIdx) {
      nodes.push(cleaned.slice(lastIdx, match.index));
    }
    const token = match[0];
    const key = `${keyPrefix}-${idx++}`;

    if (token.startsWith('`') && token.endsWith('`')) {
      nodes.push(<code key={key}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith('**') && token.endsWith('**')) {
      nodes.push(<strong key={key}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith('*') && token.endsWith('*')) {
      nodes.push(<em key={key}>{token.slice(1, -1)}</em>);
    } else if (token.startsWith('[')) {
      const linkMatch = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      if (linkMatch) {
        const [, label, rawUrl] = linkMatch;
        const safeUrl = sanitizeHref(rawUrl);
        if (safeUrl) {
          const isExternal = safeUrl.startsWith('http://') || safeUrl.startsWith('https://');
          nodes.push(
            <a
              key={key}
              href={safeUrl}
              target={isExternal ? '_blank' : undefined}
              rel={isExternal ? 'noopener noreferrer' : undefined}
              style={{ color: 'var(--accent-2)', textDecoration: 'underline' }}
            >
              {label}
            </a>,
          );
        } else {
          nodes.push(<span key={key}>{label}</span>);
        }
      } else {
        nodes.push(token);
      }
    }

    lastIdx = match.index + token.length;
  }

  if (lastIdx < cleaned.length) {
    nodes.push(cleaned.slice(lastIdx));
  }
  return nodes;
}

export interface SafeMarkdownProps {
  markdown: string;
}

export const SafeMarkdown: React.FC<SafeMarkdownProps> = ({ markdown }) => {
  const safeSource = markdown
    .replace(/<\s*script[^>]*>[\s\S]*?<\s*\/\s*script\s*>/gi, '')
    .replace(/<\s*style[^>]*>[\s\S]*?<\s*\/\s*style\s*>/gi, '');

  const lines = safeSource.split(/\r?\n/);
  const blocks: React.ReactNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block
    if (trimmed.startsWith('```')) {
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i]);
        i += 1;
      }
      i += 1; // skip closing fence
      blocks.push(
        <pre key={`code-${i}`}>
          <code>{codeLines.join('\n')}</code>
        </pre>,
      );
      continue;
    }

    // Heading
    const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const text = stripRawHtml(headingMatch[2].trim());
      const anchor = slugifyHeading(text);
      const Tag = (`h${level}` as 'h1' | 'h2' | 'h3' | 'h4');
      blocks.push(
        <Tag key={`h-${i}`} id={anchor}>
          {renderInline(text, `hi-${i}`)}
        </Tag>,
      );
      i += 1;
      continue;
    }

    // Markdown table (| col | col |)
    if (trimmed.startsWith('|') && i + 1 < lines.length && /^\|?[\s:-]+\|/.test(lines[i + 1].trim())) {
      const parseRow = (rowLine: string) =>
        rowLine
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((c) => c.trim());

      const headers = parseRow(trimmed);
      i += 2; // skip header + separator
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(parseRow(lines[i]));
        i += 1;
      }
      blocks.push(
        <div className="table-wrap" key={`tbl-${i}`} style={{ marginBottom: 14 }}>
          <table className="data-table">
            <thead>
              <tr>
                {headers.map((h, hi) => (
                  <th key={`th-${hi}`}>{renderInline(h, `th-${i}-${hi}`)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, ri) => (
                <tr key={`tr-${ri}`}>
                  {r.map((cell, ci) => (
                    <td key={`td-${ci}`}>{renderInline(cell, `td-${i}-${ri}-${ci}`)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*+]\s+/, ''));
        i += 1;
      }
      blocks.push(
        <ul key={`ul-${i}`}>
          {items.map((item, li) => (
            <li key={`li-${li}`}>{renderInline(item, `uli-${i}-${li}`)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+\.\s+/, ''));
        i += 1;
      }
      blocks.push(
        <ol key={`ol-${i}`}>
          {items.map((item, li) => (
            <li key={`oli-${li}`}>{renderInline(item, `oli-${i}-${li}`)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    // Horizontal rule
    if (/^---+$/.test(trimmed)) {
      blocks.push(<hr key={`hr-${i}`} style={{ border: 0, borderTop: '1px solid var(--border)', margin: '14px 0' }} />);
      i += 1;
      continue;
    }

    // Paragraph (strip raw HTML so bare <img onerror=...> renders empty or plain text safely)
    const strippedPara = stripRawHtml(trimmed);
    if (strippedPara.trim()) {
      blocks.push(<p key={`p-${i}`}>{renderInline(strippedPara, `pi-${i}`)}</p>);
    }
    i += 1;
  }

  return <div className="wiki-content">{blocks}</div>;
};
