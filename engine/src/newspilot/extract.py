# SPDX-License-Identifier: AGPL-3.0-only
"""Readable text and basic metadata from a news web page.

Deliberately simple and dependency-free: the text of paragraphs, list items and subheadings, without scripts,
navigation, headers, footers or asides. Metadata comes from standard tags (og:site_name, og:title,
article:published_time), and nothing is guessed when they are missing.
"""

from __future__ import annotations

import datetime as dt
import html
import re
from dataclasses import dataclass

_DROP = re.compile(r"<(script|style|noscript|nav|header|footer|aside|form|svg|figure)\b.*?</\1\s*>", re.S | re.I)
_BLOCKS = re.compile(r"<(p|li|h[1-4]|blockquote)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"[ \t\r\f\v]+")
_META = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.S | re.I)


@dataclass(frozen=True)
class Page:
    text: str
    title: str | None
    site_name: str | None
    published_at: dt.datetime | None

    @property
    def words(self) -> int:
        return len(self.text.split())


def _clean(fragment: str) -> str:
    return _SPACE.sub(" ", html.unescape(_TAG.sub(" ", fragment))).strip()


def _meta(page: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tag in _META.findall(page):
        attrs = {m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3) for m in _ATTR.finditer(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and attrs.get("content") and key not in out:
            out[key] = html.unescape(attrs["content"]).strip()
    return out


def _date(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def page_from_html(raw: str) -> Page:
    meta = _meta(raw)
    body = _DROP.sub(" ", raw)
    blocks = [_clean(m.group(2)) for m in _BLOCKS.finditer(body)]
    text = "\n".join(b for b in blocks if b)
    title_tag = _TITLE.search(raw)
    return Page(
        text=text,
        title=meta.get("og:title") or (_clean(title_tag.group(1)) if title_tag else None) or None,
        site_name=meta.get("og:site_name") or meta.get("application-name") or None,
        published_at=_date(meta.get("article:published_time")),
    )


def decode(content: bytes, content_type: str = "") -> str:
    """Bytes to text, using the declared charset when there is one."""
    match = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    for encoding in filter(None, [match.group(1) if match else None, "utf-8"]):
        try:
            return content.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return content.decode("utf-8", errors="replace")
