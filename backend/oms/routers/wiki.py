"""In-app Help & Operations Wiki serving strictly sanitized Markdown from `docs/wiki/*.md` (strict allowlist)."""

from __future__ import annotations

import html
import re
import unicodedata
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from oms.auth import AuthContext, get_settings, require_user
from oms.config import Settings

router = APIRouter(prefix="/api/wiki", tags=["wiki"])

# Strict allowlist of wiki slugs — prevents any path traversal or arbitrary file reads.
_WIKI_ALLOWLIST: dict[str, dict[str, str]] = {
    "user-guide": {
        "slug": "user-guide",
        "title": "User Guide",
        "filename": "user-guide.md",
    },
    "ops-deployment": {
        "slug": "ops-deployment",
        "title": "Operations & Deployment Guide",
        "filename": "ops-deployment.md",
    },
    "security-and-mfa": {
        "slug": "security-and-mfa",
        "title": "Security & MFA Guide",
        "filename": "security-and-mfa.md",
    },
}

_DROP_CONTENT_BLOCK_RE = re.compile(
    r"(?is)<\s*(script|style|svg|iframe|object|embed|math|noscript)\b[^>]*>.*?<\s*/\s*\1\s*>"
)
_KNOWN_HTML_TAG_RE = re.compile(
    r"(?is)<\s*/?\s*(?:script|style|svg|iframe|object|embed|img|a|form|input|meta|link|div|span|body|html|head|video|audio|source|button|textarea|select|marquee|base|math|noscript)\b[^>]*>"
)
# Strip any non-placeholder tag carrying attributes or event handlers (e.g., `<x onload=1>`, `<foo/bar=1>`),
# while preserving bare doc placeholders like `<PUBLIC_WORKER_DOMAIN>`, `<password>`, `<user_uuid>`.
_ATTR_TAG_RE = re.compile(r"(?is)<\s*[a-z][a-z0-9_-]*(?:\s+|/)[^>]*>")

_ANGLE_DANGEROUS_URL_RE = re.compile(r"(?i)<\s*(?:javascript|vbscript|data|file)\s*:[^>]*>")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)")
_INLINE_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")
_REF_MD_LINK_DEF_RE = re.compile(
    r"(?m)^[ \t]*\[[^\]]+\]:[ \t]*(?:\r?\n[ \t]*)?<?([^\s>]+)>?[ \t]*(?:(?:\"[^\"]*\"|'[^']*'|\([^)]*\))[ \t]*)?$"
)
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_SCHEME_CLEAN_RE = re.compile(r"[\x00-\x20]+")


def _strip_unicode_controls(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\t"):
            out.append(ch)
            continue
        cp = ord(ch)
        if cp <= 0x1F or 0x7F <= cp <= 0x9F or 0xE0000 <= cp <= 0xE007F:
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf"):
            continue
        out.append(ch)
    return "".join(out)


def _extract_md_destination(raw_dest: str) -> str:
    """Decode entities for inspection ONLY, stripping optional `<...>` and CommonMark title."""
    decoded = html.unescape(html.unescape(raw_dest)).strip()
    if decoded.startswith("<"):
        end_idx = decoded.find(">")
        core = decoded[1:end_idx] if end_idx != -1 else decoded[1:]
    else:
        parts = decoded.split(None, 1)
        core = parts[0] if parts else ""
    return _SCHEME_CLEAN_RE.sub("", core)


def _is_dangerous_scheme(raw_target: str) -> bool:
    # Unescape ONLY for inspection — never re-emit unescaped HTML back into Markdown (`PI-ADV-06`).
    compact = _extract_md_destination(raw_target).lower()
    return compact.startswith(("javascript:", "vbscript:", "data:", "file:"))


def _is_external_url(raw_target: str) -> bool:
    compact = _extract_md_destination(raw_target).lower()
    return compact.startswith(("http://", "https://", "//"))


def _is_safe_relative_image_url(raw_target: str) -> bool:
    compact = _extract_md_destination(raw_target)
    if not compact:
        return False
    lowered = compact.lower()
    if lowered.startswith(("javascript:", "vbscript:", "data:", "file:", "http://", "https://", "//")):
        return False
    # Allow ONLY safe local relative image paths (`/path`, `./path`, `../path`).
    return compact.startswith("/") or compact.startswith("./") or compact.startswith("../")


def sanitize_markdown(raw_md: str) -> str:
    """Iteratively strip raw HTML tags, dangerous schemes, and external beacons while preserving doc placeholders."""
    text = _strip_unicode_controls(raw_md)

    # Fixed-point iterative HTML stripping (never unescapes HTML entities back into raw markup).
    for _ in range(10):
        prev = text
        text = _DROP_CONTENT_BLOCK_RE.sub("", text)
        text = _KNOWN_HTML_TAG_RE.sub("", text)
        text = _ATTR_TAG_RE.sub("", text)
        if text == prev:
            break

    # Neutralize angle-bracketed dangerous URIs (`<javascript:...>`, `<data:...>`).
    text = _ANGLE_DANGEROUS_URL_RE.sub("[blocked-uri]", text)

    # Neutralize external, entity-encoded, angle-bracketed, or dangerous Markdown images (`D1-PI-01`).
    def _scrub_md_image(match: re.Match[str]) -> str:
        alt = match.group(1)
        dest = match.group(2)
        if _is_dangerous_scheme(dest) or not _is_safe_relative_image_url(dest):
            return f"[image: {alt}]"
        return match.group(0)

    text = _MD_IMAGE_RE.sub(_scrub_md_image, text)

    # Neutralize dangerous inline Markdown links (inspect entity-decoded target without modifying non-dangerous text).
    def _scrub_inline_link(match: re.Match[str]) -> str:
        label = match.group(1)
        target = match.group(2)
        if _is_dangerous_scheme(target):
            return f"[{label}](#blocked)"
        return match.group(0)

    text = _INLINE_MD_LINK_RE.sub(_scrub_inline_link, text)

    # Strip single-line AND multiline CommonMark reference link definitions pointing to external or dangerous URLs (`D1-PI-01`).
    def _scrub_ref_def(match: re.Match[str]) -> str:
        target = match.group(1)
        if _is_dangerous_scheme(target) or _is_external_url(target):
            return ""
        return match.group(0)

    text = _REF_MD_LINK_DEF_RE.sub(_scrub_ref_def, text)
    return text


def _slugify_heading(text: str) -> str:
    slug = re.sub(r"[^a-z0-9\s-]", "", text.lower()).strip()
    return re.sub(r"[\s-]+", "-", slug) or "section"


def render_safe_html(markdown_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Render sanitized Markdown to safe HTML (HTML-escaping all text so zero raw HTML/script survives)."""
    cleaned = sanitize_markdown(markdown_text)
    lines = cleaned.splitlines()
    html_parts: list[str] = []
    headings: list[dict[str, Any]] = []
    in_code_block = False
    code_lines: list[str] = []

    for line in lines:
        if line.strip().startswith("```"):
            if in_code_block:
                html_parts.append("<pre><code>" + html.escape("\n".join(code_lines)) + "</code></pre>")
                code_lines = []
                in_code_block = False
            else:
                in_code_block = True
            continue

        if in_code_block:
            code_lines.append(line)
            continue

        m = _HEADING_RE.match(line)
        if m:
            level = len(m.group(1))
            text = m.group(2).strip()
            anchor = _slugify_heading(text)
            headings.append({"level": level, "text": text, "id": anchor})
            html_parts.append(f'<h{level} id="{html.escape(anchor)}">{html.escape(text)}</h{level}>')
            continue

        stripped = line.strip()
        if not stripped:
            continue
        html_parts.append(f"<p>{html.escape(stripped)}</p>")

    if in_code_block and code_lines:
        html_parts.append("<pre><code>" + html.escape("\n".join(code_lines)) + "</code></pre>")

    return "\n".join(html_parts), headings


def _resolve_wiki_file(wiki_root: Path, slug: str) -> Path:
    entry = _WIKI_ALLOWLIST.get(slug)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wiki page not found")
    root_resolved = wiki_root.resolve()
    candidate = (root_resolved / entry["filename"]).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wiki page not found") from exc
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wiki file missing on disk")
    return candidate


@router.get("")
async def list_wiki_pages(
    _ctx: AuthContext = Depends(require_user),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    root_resolved = settings.wiki_root.resolve()
    for slug, meta in _WIKI_ALLOWLIST.items():
        path = (root_resolved / meta["filename"]).resolve()
        pages.append(
            {
                "slug": slug,
                "title": meta["title"],
                "available": path.exists() and path.is_file(),
            }
        )
    return pages


@router.get("/{slug:path}")
async def get_wiki_page(
    slug: str,
    _ctx: AuthContext = Depends(require_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if slug not in _WIKI_ALLOWLIST or "/" in slug or "\\" in slug or ".." in slug:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wiki page not found")
    path = _resolve_wiki_file(settings.wiki_root, slug)
    raw = path.read_text(encoding="utf-8")
    safe_md = sanitize_markdown(raw)
    safe_html, headings = render_safe_html(safe_md)
    return {
        "slug": slug,
        "title": _WIKI_ALLOWLIST[slug]["title"],
        "markdown": safe_md,
        "html": safe_html,
        "headings": headings,
    }
