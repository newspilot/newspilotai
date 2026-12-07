# SPDX-License-Identifier: AGPL-3.0-only
"""Finding a licensed photo for an article.

Only images whose licence allows reuse are ever candidates, and every candidate carries its provenance (where it
came from, its creator, its licence and licence address). In the order tried:

1. **The article's reference pages** (its research sources), but only when the page declares an open licence that
   can be read by machine (Creative Commons BY, BY-SA, CC0 or a public-domain mark, in a <link rel="license">, a
   licence meta tag or the page's structured data), or when the site owner marked the outlet as a press outlet
   (outlet_rules.press_images: a newsroom's own images). Most news photos are copyrighted, so most reference images
   are skipped, by design. link_only and blocked outlets are never fetched.
2. **Wikimedia Commons**, through its API: the licence comes from each file's metadata.
3. **Openverse**, through its API: openly licensed images from many collections.

Licences accepted: CC0, public domain, CC BY and CC BY-SA (any version). Never: non-commercial (NC), no-derivatives
(ND), "fair use" or anything unknown. A candidate must also be a raster image at least MIN_WIDTH pixels wide.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import struct
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx

from newspilot.fetch import Fetcher, FetchError, host_of, user_agent

LOG = logging.getLogger("newspilot.images")

MIN_WIDTH = 800
MAX_FILE_BYTES = 15_000_000
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
OPENVERSE_API = "https://api.openverse.org/v1/images/"
PER_QUERY = 8
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


@dataclass
class Candidate:
    origin: str  # reference, press, wikimedia, openverse
    file_url: str
    page_url: str | None
    licence: str
    licence_url: str | None
    creator: str | None = None
    title: str | None = None
    source_name: str = ""
    width: int | None = None
    height: int | None = None
    data: bytes = b""
    media_type: str = ""
    notes: list[str] = field(default_factory=list)
    alt: str = ""  # what the image check saw in it

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def credit(self) -> str:
        """What readers see under the image: who made it, where it is from, and its licence."""
        who = self.creator or self.source_name
        where = self.source_name if self.creator and self.source_name and self.source_name != self.creator else ""
        parts = [p for p in (who, where) if p]
        if self.origin == "press":
            return f"{' / '.join(parts) or 'Press image'} (press image)"
        return f"{' / '.join(parts) or 'Unknown creator'} ({self.licence})"


# ── licences ────────────────────────────────────────────────────────────────────────────────────────────────

_CC_URL = re.compile(
    r"creativecommons\.org/(?:licenses/(by|by-sa)/(\d(?:\.\d)?)|publicdomain/(zero)/1\.0|publicdomain/(mark)/1\.0)",
    re.I,
)
_CC_NAME = re.compile(r"^(?:cc[- ]?(by(?:-sa)?)[- ]?(\d(?:\.\d)?)?(?:[- ].*)?|cc0.*|public domain.*|pd(?:-.*)?)$", re.I)


def licence_from_url(url: str | None) -> tuple[str, str] | None:
    """(name, url) for an acceptable Creative Commons licence address, else None (NC and ND never match)."""
    m = _CC_URL.search(url or "")
    if not m:
        return None
    if m.group(3):
        return "CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"
    if m.group(4):
        return "Public domain", "https://creativecommons.org/publicdomain/mark/1.0/"
    kind, version = m.group(1).lower(), m.group(2)
    return f"CC {kind.upper()} {version}", f"https://creativecommons.org/licenses/{kind}/{version}/"


def licence_from_name(name: str | None, url: str | None = None) -> tuple[str, str | None] | None:
    """An acceptable licence from a short name such as "CC BY-SA 4.0", "cc-by-4.0", "CC0" or "Public domain"."""
    text = " ".join((name or "").split())
    if not text or re.search(r"\b(nc|nd|non-?commercial|no-?deriv|fair use|all rights reserved)\b", text, re.I):
        return None
    if not _CC_NAME.match(text):
        return None
    from_url = licence_from_url(url)
    if from_url:
        return from_url
    low = text.lower()
    if low.startswith("cc0"):
        return "CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"
    if low.startswith(("public domain", "pd")):
        return "Public domain", url
    m = re.match(r"cc[- ]?(by(?:-sa)?)[- ]?(\d(?:\.\d)?)?", low)
    kind, version = m.group(1), m.group(2) or "4.0"
    return f"CC {kind.upper()} {version}", f"https://creativecommons.org/licenses/{kind}/{version}/"


# ── image files ─────────────────────────────────────────────────────────────────────────────────────────────


def dimensions(data: bytes) -> tuple[str, int, int] | None:
    """(media type, width, height) read from the file itself: PNG, JPEG or WebP. None for anything else."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return "image/png", w, h
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            return "image/webp", 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if chunk == b"VP8 ":
            w, h = struct.unpack("<HH", data[26:30])
            return "image/webp", w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return "image/webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        return None
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length = int.from_bytes(data[i + 2 : i + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return "image/jpeg", w, h
            i += 2 + length
    return None


def download(sources: Sources, c: Candidate) -> Candidate | None:
    """Fetch the file and check it: a PNG, JPEG or WebP image at least MIN_WIDTH wide. Files the image APIs point to
    are licensed for reuse; images on reference pages are fetched like the pages, respecting robots.txt."""
    fetcher = sources.files if c.origin in ("wikimedia", "openverse") else sources.pages
    try:
        result = fetcher.get(c.file_url)
    except FetchError as e:
        c.notes.append(f"download refused: {e.reason}")
        return None
    found = dimensions(result.content)
    if found is None:
        c.notes.append("not a PNG, JPEG or WebP image")
        return None
    c.media_type, c.width, c.height = found
    if c.width < MIN_WIDTH:
        c.notes.append(f"too small ({c.width}px wide)")
        return None
    c.data = result.content
    return c


# ── 1. reference pages and press outlets ────────────────────────────────────────────────────────────────────

_TAG = re.compile(r"<(meta|link|a)\b[^>]*>", re.I)
_ATTR = re.compile(r'([a-zA-Z:_-]+)\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)')
_JSONLD = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)


def _attrs(tag: str) -> dict[str, str]:
    return {k.lower(): html.unescape(v.strip("\"'")) for k, v in _ATTR.findall(tag)}


def _jsonld_values(node: Any, key: str) -> list[Any]:
    out: list[Any] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                out.append(v)
            out += _jsonld_values(v, key)
    elif isinstance(node, list):
        for v in node:
            out += _jsonld_values(v, key)
    return out


def page_licence_and_image(page_html: str, page_url: str) -> tuple[tuple[str, str] | None, str | None, str | None]:
    """(licence, image address, image author) declared by an article page."""
    licence = None
    image = author = None
    for tag in _TAG.finditer(page_html):
        a = _attrs(tag.group(0))
        name = (a.get("name") or a.get("property") or "").lower()
        if "license" in (a.get("rel") or "").lower().split() and a.get("href"):
            licence = licence or licence_from_url(a["href"])
        elif name in ("license", "dc.rights", "dcterms.license", "dc.license", "dcterms.rights"):
            licence = licence or licence_from_url(a.get("content")) or licence_from_name(a.get("content"))
        elif name in ("og:image", "og:image:url", "twitter:image") and a.get("content") and not image:
            image = urljoin(page_url, a["content"])
    for block in _JSONLD.findall(page_html):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for value in _jsonld_values(data, "license"):
            licence = licence or licence_from_url(value if isinstance(value, str) else None)
        for value in _jsonld_values(data, "author"):
            if isinstance(value, dict) and value.get("name") and not author:
                author = str(value["name"])
    return licence, image, author


def from_reference(fetcher: Fetcher, page_url: str, outlet_name: str, *, press: bool) -> Candidate | None:
    try:
        result = fetcher.get(page_url)
    except FetchError:
        return None
    if result.tdm_reserved and not press:
        return None  # the publisher reserved its content from text and data mining
    page = result.content[:2_000_000].decode("utf-8", "replace")
    licence, image, author = page_licence_and_image(page, result.url)
    if not image or not image.startswith("https://"):
        return None
    if press:
        return Candidate("press", image, page_url, "Press image, used with the site owner's permission", None,
                         None, None, outlet_name or host_of(page_url))  # fmt: skip
    if licence is None:
        return None
    return Candidate(
        "reference", image, page_url, licence[0], licence[1], author, None, outlet_name or host_of(page_url)
    )


# ── 2. Wikimedia Commons ────────────────────────────────────────────────────────────────────────────────────


def _plain(value: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", str((value or {}).get("value") if isinstance(value, dict) else value or ""))
    return " ".join(html.unescape(text).split())[:200]


def from_commons(api: httpx.Client, query: str) -> list[Candidate]:
    params = {
        "action": "query", "format": "json", "formatversion": "2", "generator": "search",
        "gsrsearch": f"{query} filetype:bitmap", "gsrnamespace": "6", "gsrlimit": str(PER_QUERY),
        "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": "1600",
    }  # fmt: skip
    data = api.get(COMMONS_API, params=params, headers={"User-Agent": user_agent()}).json()
    out = []
    for page in (data.get("query") or {}).get("pages") or []:
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        if _plain(meta.get("NonFree")).lower() == "true" or info.get("mime") not in IMAGE_TYPES:
            continue
        licence = licence_from_name(_plain(meta.get("LicenseShortName")), _plain(meta.get("LicenseUrl")))
        if licence is None:
            continue
        url = info.get("thumburl") or info.get("url")
        if not url:
            continue
        title = re.sub(r"^File:|\.\w+$", "", str(page.get("title") or "")).strip()
        out.append(Candidate("wikimedia", url, info.get("descriptionurl"), licence[0], licence[1],
                             _plain(meta.get("Artist")) or None, title, "Wikimedia Commons"))  # fmt: skip
    return out


# ── 3. Openverse ────────────────────────────────────────────────────────────────────────────────────────────

_OPENVERSE = {"by": "CC BY", "by-sa": "CC BY-SA", "cc0": "CC0", "pdm": "Public domain"}


def from_openverse(api: httpx.Client, query: str) -> list[Candidate]:
    params = {"q": query, "license": ",".join(_OPENVERSE), "page_size": str(PER_QUERY), "mature": "false"}
    data = api.get(OPENVERSE_API, params=params, headers={"User-Agent": user_agent()}).json()
    out = []
    for r in data.get("results") or []:
        kind = str(r.get("license") or "").lower()
        if kind not in _OPENVERSE or not r.get("url"):
            continue
        name = _OPENVERSE[kind] + (
            f" {r['license_version']}" if r.get("license_version") and kind not in ("pdm",) else ""
        )
        out.append(Candidate("openverse", r["url"], r.get("foreign_landing_url"), name.strip(), r.get("license_url"),
                             r.get("creator") or None, r.get("title") or None,
                             str(r.get("source") or r.get("provider") or "Openverse").replace("_", " ").title(),
                             width=r.get("width"), height=r.get("height")))  # fmt: skip
    return out


# ── putting it together ─────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Sources:
    """Where image searches go. pages: the robots-respecting fetcher (reference pages). files: a fetcher for the
    licensed files the APIs point to. api: an HTTP client for the Wikimedia and Openverse APIs."""

    pages: Fetcher
    files: Fetcher
    api: httpx.Client

    @classmethod
    def default(cls) -> Sources:
        return cls(Fetcher(), Fetcher(respect_robots=False, max_bytes=MAX_FILE_BYTES), httpx.Client(timeout=20))


def candidates(sources: Sources, queries: list[str], references: list[tuple[str, str, bool]]) -> list[Candidate]:
    """Every licensed candidate, in the order to try them. references: (page address, outlet name, press?)."""
    found: list[Candidate] = []
    for url, outlet, press in references:
        c = from_reference(sources.pages, url, outlet, press=press)
        if c:
            found.append(c)
    for search in (from_commons, from_openverse):
        for q in queries:
            try:
                found += search(sources.api, q)
            except (httpx.HTTPError, ValueError) as e:
                LOG.warning("image search %s failed: %s", search.__name__, type(e).__name__)
                break
    seen, unique = set(), []
    for c in found:
        if c.file_url not in seen:
            seen.add(c.file_url)
            unique.append(c)
    return unique
