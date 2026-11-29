# SPDX-License-Identifier: AGPL-3.0-only
"""Cleaning model-written article HTML before it is stored or published.

Model output is untrusted: it can contain scripts, styles, odd attributes or invented links. clean() keeps only a
small set of article tags, drops every attribute except a link's href, removes script-like elements together with
their content, and keeps the text of everything else, correctly escaped.

Links are kept only if the caller allows them (normally: the research sources the article was written from), at
most one per outlet and max_links in all. Every other link is unwrapped, so its text stays and the link goes.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

ALLOWED_TAGS = {
    "h2",
    "h3",
    "h4",
    "p",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "strong",
    "em",
    "a",
    "blockquote",
}
# Elements removed together with everything inside them.
DROP_WITH_CONTENT = {
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "noscript",
    "template",
    "svg",
    "math",
    "head",
    "title",
    "form",
    "button",
    "select",
    "textarea",
}
VOID = {"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "base", "col", "embed", "param", "track"}
_FENCE = re.compile(r"^\s*```[a-zA-Z]*\s*\n?|\n?\s*```\s*$")


@dataclass
class Cleaned:
    html: str
    kept_links: list[str] = field(default_factory=list)
    dropped_links: list[str] = field(default_factory=list)

    @property
    def words(self) -> int:
        return word_count(self.html)


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


class _Cleaner(HTMLParser):
    def __init__(self, allow_link: Callable[[str], bool], max_links: int) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []
        self.skip_depth = 0
        self.skip_tag: str | None = None
        self.link_open: list[bool] = []  # per <a>: was it kept?
        self.allow_link, self.max_links = allow_link, max_links
        self.kept: list[str] = []
        self.dropped: list[str] = []
        self.outlets: set[str] = set()

    def handle_starttag(self, tag, attrs):
        if self.skip_depth:
            if tag == self.skip_tag:
                self.skip_depth += 1
            return
        if tag in DROP_WITH_CONTENT:
            if tag not in VOID:
                self.skip_tag, self.skip_depth = tag, 1
            return
        if tag not in ALLOWED_TAGS:
            return
        if tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            ok = (
                href.startswith(("https://", "http://"))
                and self.allow_link(href)
                and _host(href) not in self.outlets
                and len(self.kept) < self.max_links
            )
            self.link_open.append(ok)
            if ok:
                self.kept.append(href)
                self.outlets.add(_host(href))
                self.out.append(f'<a href="{html.escape(href, quote=True)}">')
            elif href:
                self.dropped.append(href)
            return
        self.stack.append(tag)
        self.out.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if self.skip_depth:
            if tag == self.skip_tag:
                self.skip_depth -= 1
            return
        if tag == "a":
            if self.link_open and self.link_open.pop():
                self.out.append("</a>")
            return
        if tag in self.stack:
            while self.stack:  # close anything left open inside it
                open_tag = self.stack.pop()
                self.out.append(f"</{open_tag}>")
                if open_tag == tag:
                    break

    def handle_startendtag(self, tag, attrs):
        if tag in ALLOWED_TAGS and tag != "a" and not self.skip_depth:
            self.out.append(f"<{tag}></{tag}>")

    def handle_data(self, data):
        if not self.skip_depth:
            self.out.append(html.escape(data, quote=False))

    def close(self):
        super().close()
        while self.link_open:
            if self.link_open.pop():
                self.out.append("</a>")
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")


def strip_wrappers(text: str) -> str:
    """Remove a code fence or a full-document wrapper a model sometimes adds around the article."""
    text = _FENCE.sub("", text.strip())
    body = re.search(r"<body\b[^>]*>(.*)</body\s*>", text, re.S | re.I)
    return body.group(1) if body else text


def clean(raw: str, *, allow_link: Callable[[str], bool] = lambda url: False, max_links: int = 5) -> Cleaned:
    parser = _Cleaner(allow_link, max_links)
    parser.feed(strip_wrappers(raw))
    parser.close()
    out = re.sub(r"<(p|li|h[2-4]|td|th)>\s*</\1>", "", "".join(parser.out))  # empty blocks
    return Cleaned(out.strip(), parser.kept, parser.dropped)


def text_of(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()


def word_count(fragment: str) -> int:
    return len(text_of(fragment).split())
