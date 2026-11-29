# SPDX-License-Identifier: AGPL-3.0-only
"""Making article and page HTML from Directus safe to show.

Text in Directus can be written by editors or by the engine, and pasted from anywhere, so it is cleaned on the way
out: only ordinary article elements and a few of their attributes are kept; scripts, styles, forms and event
handlers are removed with their content; links must be http(s), mailto or on the site; embeds only from a few
video players. Images stored in Directus are rewritten to the website's own /media/ address, so readers never see
the Directus address and unpublished files stay private.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

TAGS = {
    "p", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "strong", "b", "em", "i", "u", "s", "sub",
    "sup", "a", "br", "hr", "code", "pre", "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
    "figure", "figcaption", "img", "iframe", "span", "div", "small", "mark",
}  # fmt: skip
# Elements with no closing tag (HTML's void elements): never counted as open.
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
DROP_WITH_CONTENT = {"script", "style", "noscript", "template", "object", "embed", "form", "svg", "math", "head"}
ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "width", "height"},
    "iframe": {"src", "width", "height", "title", "allowfullscreen"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    "blockquote": {"cite"},
}
EMBED_HOSTS = {"www.youtube.com", "www.youtube-nocookie.com", "player.vimeo.com"}
_UUID = re.compile(r"/assets/([0-9a-fA-F-]{36})")


class _Cleaner(HTMLParser):
    def __init__(self, cms_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []
        self.skip = 0
        self.cms_host = (urlsplit(cms_url).hostname or "").lower() if cms_url else ""

    def _url(self, tag: str, name: str, value: str) -> str | None:
        value = value.strip()
        parts = urlsplit(value)
        if tag == "img" and name == "src":
            match = _UUID.search(parts.path)
            if match and (not parts.netloc or (parts.hostname or "").lower() == self.cms_host):
                return f"/media/{match.group(1).lower()}?w=1280"
            return value if parts.scheme == "https" else None
        if tag == "iframe":
            return value if parts.scheme == "https" and (parts.hostname or "") in EMBED_HOSTS else None
        if parts.scheme in ("http", "https", "mailto") or (not parts.scheme and value.startswith(("/", "#"))):
            return value if not value.startswith("//") else None
        return None

    def handle_starttag(self, tag, attrs):
        if self.skip or tag in DROP_WITH_CONTENT:
            if tag not in VOID:
                self.skip += 1
            return
        if tag not in TAGS:
            return
        kept = []
        for name, value in attrs:
            if name not in ATTRS.get(tag, ()) or value is None and name != "allowfullscreen":
                continue
            if name in ("href", "src", "cite"):
                value = self._url(tag, name, value or "")
                if value is None:
                    if tag in ("img", "iframe"):
                        return  # an image or embed we cannot show safely is left out
                    continue
            if name in ("width", "height", "colspan", "rowspan") and not str(value).isdigit():
                continue
            kept.append((name, value))
        if tag in ("img", "iframe") and not any(n == "src" for n, _ in kept):
            return
        if tag == "a" and any(n == "href" and v.startswith(("http://", "https://")) for n, v in kept):
            kept.append(("rel", "noopener"))
        if tag in ("img", "iframe"):
            kept.append(("loading", "lazy"))
        rendered = "".join(f' {n}="{html.escape(str(v), quote=True)}"' if v is not None else f" {n}" for n, v in kept)
        self.out.append(f"<{tag}{rendered}>")
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.stack and self.stack[-1] == tag:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skip:
            if tag not in VOID:
                self.skip -= 1
            return
        if tag in self.stack:
            while self.stack:
                open_tag = self.stack.pop()
                self.out.append(f"</{open_tag}>")
                if open_tag == tag:
                    break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))


def clean(raw: str | None, *, cms_url: str | None = None) -> str:
    """Safe HTML for an article's or page's body."""
    parser = _Cleaner(cms_url)
    parser.feed(raw or "")
    parser.close()
    parser.out.extend(f"</{t}>" for t in reversed(parser.stack))
    return "".join(parser.out)


def file_ids(raw: str | None) -> set[str]:
    """The Directus files an article's body shows (so the website may serve them)."""
    return {m.lower() for m in _UUID.findall(raw or "")}
