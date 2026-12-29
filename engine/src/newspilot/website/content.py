# SPDX-License-Identifier: AGPL-3.0-only
"""What the website shows, read from the site's Directus: only items that are published, and only published
articles' files.

Every query asks Directus for status "published" and a publication time that has passed, so drafts and scheduled
articles never reach readers. Results are kept for CACHE_SECONDS, so a busy site does not query Directus on every
page view, and new articles appear within about a minute.
"""

from __future__ import annotations

import datetime as dt
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from newspilot.directus_schema import ARTICLES, AUTHORS, CATEGORIES, PAGES
from newspilot.website import sanitize

CACHE_SECONDS = 60
INDEX_CACHE_SECONDS = 300
# Published, and either with no publication time (published straight in Directus) or one that has passed (so a
# scheduled article stays hidden until its time).
PUBLISHED = {
    "filter[status][_eq]": "published",
    "filter[_or][0][published_at][_null]": "true",
    "filter[_or][1][published_at][_lte]": "$NOW",
}
SUMMARY_FIELDS = (
    "id,title,slug,short_description,featured_image,featured_image_alt,published_at,content_updated,tags,noindex,"
    "category.name,category.slug,author.name,author.slug,redirect_to,ai_disclosure"
)
STORY_FIELDS = (
    SUMMARY_FIELDS + ",content,featured_image_credit,featured_image_licence_url,featured_image_source_url,"
    "meta_title,meta_description,dateline,key_takeaways,key_facts,"
    "corrections,is_sponsored,has_affiliate_links,redirect_to.slug,redirect_to.category.slug,"
    "author.role,author.description,author.image,author.location,author.experience,author.alumni_of,"
    "author.expertise,author.credentials,author.previously"
)
PERSON_FIELDS = "id,name,slug,role,description,image,location,experience,alumni_of,expertise,credentials,previously"
RESERVED = {"about", "admin", "api", "author", "tag", "search", "legal", "media", "article", "feed.xml", "sitemap.xml",
            "news-sitemap.xml", "robots.txt", "llms.txt", "healthz", "slack", "static", "favicon.ico",
            "newsletter"}  # fmt: skip


def slugify(text: str) -> str:
    return re.sub(r"[^\w]+", "-", (text or "").lower()).strip("-")[:80]


def _time(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def _http(value: Any) -> str:
    """A web address safe to link to, or empty."""
    text = str(value or "").strip()
    return text if text.startswith(("https://", "http://")) and " " not in text else ""


def _list(value: Any) -> list:
    return [v for v in value if v] if isinstance(value, list) else []


@dataclass
class Person:
    name: str
    slug: str
    role: str = ""
    bio: str = ""
    image: str | None = None
    location: str = ""
    experience: str = ""
    alumni_of: str = ""
    expertise: list[str] = field(default_factory=list)
    credentials: list[str] = field(default_factory=list)
    previously: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, d: dict[str, Any] | None) -> Person | None:
        if not isinstance(d, dict) or not d.get("name"):
            return None
        return cls(
            name=str(d["name"]), slug=str(d.get("slug") or slugify(d["name"])), role=d.get("role") or "",
            bio=d.get("description") or "", image=d.get("image") if isinstance(d.get("image"), str) else None,
            location=d.get("location") or "", experience=d.get("experience") or "", alumni_of=d.get("alumni_of") or "",
            expertise=_list(d.get("expertise")), credentials=_list(d.get("credentials")),
            previously=_list(d.get("previously")),
        )  # fmt: skip

    @property
    def path(self) -> str:
        return f"/author/{self.slug}"


@dataclass
class Section:
    name: str
    slug: str
    description: str = ""
    intro: str = ""

    @property
    def path(self) -> str:
        return f"/{self.slug}/"


@dataclass
class Summary:
    id: str
    title: str
    slug: str
    standfirst: str = ""
    image: str | None = None
    image_alt: str = ""
    published_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    section: Section | None = None
    author: Person | None = None
    tags: list[str] = field(default_factory=list)
    noindex: bool = False
    redirected: bool = False
    reviewed_by_person: bool = True

    @property
    def path(self) -> str:
        return f"/{self.section.slug}/{self.slug}" if self.section else f"/article/{self.slug}"

    @property
    def modified(self) -> dt.datetime | None:
        return self.updated_at or self.published_at


@dataclass
class Story(Summary):
    body: str = ""
    image_credit: str = ""
    image_licence_url: str = ""
    image_source_url: str = ""
    meta_title: str = ""
    meta_description: str = ""
    dateline: str = ""
    takeaways: list[str] = field(default_factory=list)
    facts: list[dict] = field(default_factory=list)
    corrections: list[dict] = field(default_factory=list)
    sponsored: bool = False
    affiliate: bool = False
    redirect_path: str | None = None
    files: set[str] = field(default_factory=set)


def _summary(d: dict[str, Any], cls=Summary, **extra) -> Summary:
    cat = d.get("category") if isinstance(d.get("category"), dict) else None
    section = Section(cat["name"], cat["slug"]) if cat and cat.get("slug") and cat.get("name") else None
    return cls(
        id=str(d["id"]), title=str(d.get("title") or ""), slug=str(d.get("slug") or d["id"]),
        standfirst=d.get("short_description") or "",
        image=d.get("featured_image") if isinstance(d.get("featured_image"), str) else None,
        image_alt=d.get("featured_image_alt") or "", published_at=_time(d.get("published_at")),
        updated_at=_time(d.get("content_updated")), section=section, author=Person.of(d.get("author")),
        tags=[str(t) for t in _list(d.get("tags"))], noindex=bool(d.get("noindex")),
        redirected=bool(d.get("redirect_to")), reviewed_by_person=d.get("ai_disclosure") != "not_human_reviewed",
        **extra,
    )  # fmt: skip


def _story(d: dict[str, Any], cms_url: str | None) -> Story:
    target = d.get("redirect_to") if isinstance(d.get("redirect_to"), dict) else None
    redirect = None
    if target and target.get("slug"):
        cat = target.get("category") if isinstance(target.get("category"), dict) else None
        redirect = f"/{cat['slug']}/{target['slug']}" if cat and cat.get("slug") else f"/article/{target['slug']}"
    facts = d.get("key_facts")
    facts = facts.get("facts") if isinstance(facts, dict) else facts
    return _summary(
        d, Story, body=sanitize.clean(d.get("content"), cms_url=cms_url),
        image_credit=d.get("featured_image_credit") or "",
        image_licence_url=_http(d.get("featured_image_licence_url")),
        image_source_url=_http(d.get("featured_image_source_url")),
        meta_title=d.get("meta_title") or "", meta_description=d.get("meta_description") or "",
        dateline=d.get("dateline") or "", takeaways=[str(x) for x in _list(d.get("key_takeaways"))],
        facts=[f for f in _list(facts) if isinstance(f, dict) and f.get("label") and f.get("value")],
        corrections=[c for c in _list(d.get("corrections")) if isinstance(c, dict) and c.get("text")],
        sponsored=bool(d.get("is_sponsored")), affiliate=bool(d.get("has_affiliate_links")), redirect_path=redirect,
        files=sanitize.file_ids(d.get("content")),
    )  # fmt: skip


class Cache:
    def __init__(self) -> None:
        self._data: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key, ttl: float, load):
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit and hit[0] > now:
                return hit[1]
        value = load()
        with self._lock:
            if len(self._data) > 5000:
                self._data.clear()
            self._data[key] = (now + ttl, value)
        return value


class DirectusContent:
    """Published content of one site, from its Directus."""

    def __init__(self, client, *, cms_url: str | None = None, cache: Cache | None = None, key: Any = None) -> None:
        self._client = client
        self._cms_url = cms_url
        self._cache = cache or Cache()
        self._key = key

    def _get(self, name, ttl, load):
        return self._cache.get((self._key, name), ttl, load)

    def _articles(self, fields: str, **params) -> list[dict[str, Any]]:
        return self._client.items(ARTICLES, fields=fields, sort="-published_at", **PUBLISHED, **params)

    def latest(self, *, limit: int, offset: int = 0, section: str | None = None, author: str | None = None):
        params: dict[str, Any] = {"limit": limit, "offset": offset, "filter[redirect_to][_null]": "true"}
        if section:
            params["filter[category][slug][_eq]"] = section
        if author:
            params["filter[author][slug][_eq]"] = author
        rows = self._get(("latest", limit, offset, section, author), CACHE_SECONDS,
                         lambda: self._articles(SUMMARY_FIELDS, **params))  # fmt: skip
        return [_summary(r) for r in rows]

    def search(self, query: str, *, limit: int) -> list[Summary]:
        rows = self._get(("search", query, limit), CACHE_SECONDS,
                         lambda: self._articles(SUMMARY_FIELDS, search=query, limit=limit))  # fmt: skip
        return [_summary(r) for r in rows if not r.get("redirect_to")]

    def index(self) -> list[Summary]:
        """Every published article, in short form (for tags and sitemaps)."""
        rows = self._get("index", INDEX_CACHE_SECONDS, lambda: self._articles(SUMMARY_FIELDS, limit=-1))
        return [_summary(r) for r in rows]

    def story(self, slug: str) -> Story | None:
        rows = self._get(("story", slug), CACHE_SECONDS,
                         lambda: self._articles(STORY_FIELDS, limit=1, **{"filter[slug][_eq]": slug}))  # fmt: skip
        return _story(rows[0], self._cms_url) if rows else None

    def sections(self) -> list[Section]:
        rows = self._get("sections", CACHE_SECONDS, lambda: self._client.items(
            CATEGORIES, fields="name,slug,description,intro", sort="sort,name"))  # fmt: skip
        return [
            Section(r["name"], r["slug"], r.get("description") or "",
                    sanitize.clean(r.get("intro"), cms_url=self._cms_url))
            for r in rows if r.get("name") and r.get("slug") and r["slug"] not in RESERVED
        ]  # fmt: skip

    def people(self) -> list[Person]:
        rows = self._get("people", CACHE_SECONDS, lambda: self._client.items(AUTHORS, fields=PERSON_FIELDS))
        return [p for p in (Person.of(r) for r in rows) if p]

    def pages(self) -> list[dict[str, Any]]:
        rows = self._get("pages", CACHE_SECONDS, lambda: self._client.items(
            PAGES, fields="title,slug,content,meta_title,meta_description,date_updated,date_created"))  # fmt: skip
        return [{**r, "content": sanitize.clean(r.get("content"), cms_url=self._cms_url)}
                for r in rows if r.get("title") and r.get("slug")]  # fmt: skip

    def file_allowed(self, file_id: str, logo: str | None) -> bool:
        """Only files that published content shows: the logo, a published article's image or inline image, or an
        author's photo. Anything else in Directus stays private."""
        file_id = file_id.lower()
        if logo and file_id == logo.lower():
            return True
        if any(s.image and s.image.lower() == file_id for s in self.index()):
            return True
        if any(p.image and p.image.lower() == file_id for p in self.people()):
            return True
        inline = self._get(("inline", file_id), CACHE_SECONDS, lambda: self._articles(
            "id", limit=1, **{"filter[content][_contains]": file_id}))  # fmt: skip
        return bool(inline)

    def file(self, file_id: str, width: int | None) -> tuple[bytes, str] | None:
        return self._client.asset(file_id, width)
