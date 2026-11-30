# SPDX-License-Identifier: AGPL-3.0-only
"""Publishing to Directus, the CMS every open-source site uses (newspilot.directus_schema has the layout).

Setup for each site (docs/directus.md has the steps):
- the setting directus.url and the secret directus.token (a static token for a Directus user that NewsPilot AI
  writes as; it must not be an editor's own account, so the engine can tell its own changes from a person's);
- `newspilot directus setup SLUG --apply`, once, with an admin token, to add the layout and a demo author.

What the worker does on each pass (worker steps "cms" and "publish"):
1. **Reads categories and authors** from Directus every CMS_SYNC_MINUTES, so the engine files ideas under the
   site's real categories and signs articles with its real authors.
2. **Sends articles.** In "human" mode a checked article is saved in Directus as a **draft**, for an editor. In
   "auto" mode an auto-approved article is published straight away, within the site's publishing limits, and
   marked "not reviewed by a person".
3. **Watches what editors do in Directus:**
   - an editor publishes a draft: that is their approval. The engine records it with the checklist they ticked
     (review_checklist), saves any text they changed as a new revision, and marks the article published;
   - published without the full checklist, or by the NewsPilot account itself rather than a person: the item is
     put back to draft and the editors are told why;
   - an editor edits a live article: the edit is recorded as a new revision approved by that person;
   - an editor unpublishes, archives or deletes an item: the engine records that too.

Every Directus address is checked to be a public one, unless the operator sets NEWSPILOT_ALLOW_PRIVATE_CMS=1 (for a
Directus on the same private network as a self-hosted engine).
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import os
import re
import secrets
import socket
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit, categories, images, settings, slack, workflow
from newspilot.db.models import (
    Article,
    ArticleCheck,
    ArticleImageState,
    ArticlePublication,
    ArticleRevision,
    Author,
    Category,
    ResearchSource,
    TenantSchedule,
    TenantSecret,
)
from newspilot.directus_schema import (
    ARTICLES,
    AUTHORS,
    CATEGORIES,
    DEMO_AUTHOR,
    LAYOUT,
    PAGES,
    REVIEW_CHECKLIST,
    SITE_COLLECTIONS,
    SITE_FIELD,
    plan,
)
from newspilot.fetch import is_public_address
from newspilot.secret_store import LocalKeyProvider, SecretStore, SecretValue
from newspilot.tenancy import TenantContext, current_context, tenant_session

LOG = logging.getLogger("newspilot.directus")

URL_SETTING = "directus.url"
SITE_KEY_SETTING = "directus.site"
REVIEW_SETTING = "directus.review"
ACCESS_KEY_NAME = "directus.token"
ALLOW_PRIVATE_ENV = "NEWSPILOT_ALLOW_PRIVATE_CMS"
CMS_SYNC_MINUTES = 15
IMAGE_WAIT = dt.timedelta(minutes=30)
PER_PASS = 10
TIMEOUT_SECONDS = 20
MAX_ASSET_BYTES = 15 * 1024 * 1024
WATCHED = ("in_review", "approved", "published", "unpublished")
READ_FIELDS = "id,status,title,short_description,content,user_updated,review_checklist,date_updated,published_at"


class DirectusError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Directus answered {status}: {message}" if status else message)
        self.status = status


# ── the client ──────────────────────────────────────────────────────────────────────────────────────────────


def check_address(url: str, *, allow_private: bool | None = None, resolver=None) -> None:
    """Refuse a Directus address that is not public (unless the operator allows private ones)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise DirectusError(0, f"{URL_SETTING} must be an http or https address")
    if allow_private is None:
        allow_private = os.environ.get(ALLOW_PRIVATE_ENV, "").strip() == "1"
    if allow_private:
        return
    if parts.scheme != "https":
        raise DirectusError(0, f"{URL_SETTING} must use https")
    try:
        addresses = [str(ipaddress.ip_address(parts.hostname))]
    except ValueError:
        try:
            resolve = resolver or (lambda h, p: sorted({i[4][0] for i in socket.getaddrinfo(h, p)}))
            addresses = resolve(parts.hostname, parts.port or 443)
        except OSError as e:
            raise DirectusError(0, f"cannot resolve {parts.hostname}") from e
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise DirectusError(
            0, f"{parts.hostname} is not a public address (see {ALLOW_PRIVATE_ENV} in docs/directus.md)"
        )


class DirectusClient:
    def __init__(self, base_url: str, token: SecretValue, http: httpx.Client | None = None) -> None:
        check_address(base_url)
        self.base = base_url.rstrip("/")
        self._token = token
        self._http = http or httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)

    def request(self, method: str, path: str, *, params=None, json=None) -> Any:
        r = self._http.request(
            method, self.base + path, params=params, json=json,
            headers={"Authorization": f"Bearer {self._token.reveal()}"},
        )  # fmt: skip
        if r.status_code == 204:
            return None
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            errors = body.get("errors") if isinstance(body, dict) else None
            message = (errors[0].get("message") if errors else None) or r.reason_phrase
            raise DirectusError(r.status_code, str(message)[:300])
        return body.get("data") if isinstance(body, dict) else None

    def me(self) -> str:
        return str(self.request("GET", "/users/me", params={"fields": "id"})["id"])

    def items(self, collection: str, **params: Any) -> list[dict[str, Any]]:
        return self.request("GET", f"/items/{collection}", params={"limit": -1, **params}) or []

    def create(self, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"/items/{collection}", json=data)

    def update(self, collection: str, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        return self.request("PATCH", f"/items/{collection}/{item_id}", json=data)

    def save_version(self, collection: str, item_id: str, version_id: str | None, data: dict[str, Any]) -> str:
        """Save changes to an item as a content version (the live item is untouched): a new version, or more changes
        to an existing one. An editor compares and promotes it in Directus. Returns the version's id."""
        if version_id is None:
            created = self.request("POST", "/versions", json={
                "name": "NewsPilot AI update", "key": f"newspilot-{uuid.uuid4().hex[:12]}",
                "collection": collection, "item": str(item_id),
            })  # fmt: skip
            version_id = str(created["id"])
        self.request("POST", f"/versions/{version_id}/save", json=data)
        return version_id

    def upload(self, data: bytes, filename: str, media_type: str, *, title: str, description: str,
               folder: str | None = None) -> str:  # fmt: skip
        """Add a file to Directus Files (in a folder, if given). Returns its id."""
        fields = {"title": title, "description": description, **({"folder": folder} if folder else {})}
        r = self._http.post(
            f"{self.base}/files", data=fields,
            files={"file": (filename, data, media_type)}, headers={"Authorization": f"Bearer {self._token.reveal()}"},
        )  # fmt: skip
        if r.status_code >= 400:
            raise DirectusError(r.status_code, r.text[:300])
        return str(r.json()["data"]["id"])

    def asset(self, file_id: str, width: int | None = None) -> tuple[bytes, str] | None:
        """An image file, resized by Directus when asked (falls back to the original if resizing is not allowed).
        Only images, and at most MAX_ASSET_BYTES."""
        attempts = [{"width": width, "quality": 80, "format": "auto", "withoutEnlargement": "true"}] if width else []
        for params in [*attempts, {}]:
            with self._http.stream("GET", f"{self.base}/assets/{file_id}", params=params,
                                   headers={"Authorization": f"Bearer {self._token.reveal()}"}) as r:  # fmt: skip
                if r.status_code in (400, 403) and params:
                    continue  # resizing not allowed in this Directus: send the original
                if r.status_code != 200:
                    return None
                media_type = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if not media_type.startswith("image/") or media_type == "image/svg+xml":
                    return None  # never serve scripts or documents from a site's address
                data = bytearray()
                for chunk in r.iter_bytes():
                    data += chunk
                    if len(data) > MAX_ASSET_BYTES:
                        return None
                return bytes(data), media_type
        return None

    def existing_layout(self) -> dict[str, set[str]]:
        names = {c["collection"] for c in self.request("GET", "/collections") or []}
        return {
            c.name: {f["field"] for f in self.request("GET", f"/fields/{c.name}") or []}
            for c in LAYOUT
            if c.name in names
        }


def _default_client(url: str, token: SecretValue) -> DirectusClient:
    return DirectusClient(url, token)


def _store(store: SecretStore | None) -> SecretStore:
    return store or SecretStore(LocalKeyProvider.from_env())


@dataclass(frozen=True)
class DirectusConfig:
    url: str
    token: SecretValue
    site_key: str | None = None  # set when several sites share this Directus
    review: str = "directus"  # where editors approve: "directus", or "outside" (Directus gets approved articles only)


def config(session: Session, store: SecretStore | None = None) -> DirectusConfig | None:
    """The site's Directus, or None if it has not set one up."""
    ctx = current_context(session)
    url = settings.get(session, URL_SETTING)
    if not url or session.get(TenantSecret, (ctx.tenant_id, ACCESS_KEY_NAME)) is None:
        return None
    token = _store(store).get(session, ACCESS_KEY_NAME)
    if token is None:
        return None
    return DirectusConfig(url, token, settings.get(session, SITE_KEY_SETTING) or None,
                          settings.get(session, REVIEW_SETTING) or "directus")  # fmt: skip


class SiteClient:
    """One site's view of a Directus shared by several sites (directus.site).

    Reads of the site collections (SITE_COLLECTIONS) are limited to items tagged with the key; items it creates are
    tagged with it; it updates only the site's own items, and never moves an item to another site; files go in the
    site's own folder. Everything else is passed through. The engine's code is the same either way."""

    def __init__(self, inner, key: str) -> None:
        self._inner, self.key, self._folder = inner, key, None

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def items(self, collection: str, **params: Any) -> list[dict[str, Any]]:
        if collection in SITE_COLLECTIONS:
            params[f"filter[{SITE_FIELD}][_eq]"] = self.key
        return self._inner.items(collection, **params)

    def _own(self, collection: str, item_id: str) -> None:
        if collection in SITE_COLLECTIONS and not self.items(collection, fields="id", limit=1,
                                                             **{"filter[id][_eq]": str(item_id)}):  # fmt: skip
            raise DirectusError(404, f"{collection} item {item_id} is not this site's")

    def create(self, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        if collection in SITE_COLLECTIONS:
            data = {**data, SITE_FIELD: self.key}
        return self._inner.create(collection, data)

    def update(self, collection: str, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        self._own(collection, item_id)
        return self._inner.update(collection, item_id, {k: v for k, v in data.items() if k != SITE_FIELD})

    def save_version(self, collection: str, item_id: str, version_id: str | None, data: dict[str, Any]) -> str:
        self._own(collection, item_id)
        return self._inner.save_version(collection, item_id, version_id,
                                        {k: v for k, v in data.items() if k != SITE_FIELD})  # fmt: skip

    def folder(self) -> str:
        """The site's own folder in Directus Files, made the first time it is needed."""
        if self._folder is None:
            name = f"site-{self.key}"
            found = self._inner.request("GET", "/folders", params={"filter[name][_eq]": name, "fields": "id",
                                                                    "limit": 1})  # fmt: skip
            self._folder = (
                str(found[0]["id"])
                if found
                else str(self._inner.request("POST", "/folders", json={"name": name})["id"])
            )
        return self._folder

    def upload(self, data: bytes, filename: str, media_type: str, *, title: str, description: str,
               folder: str | None = None) -> str:  # fmt: skip
        return self._inner.upload(data, filename, media_type, title=title, description=description,
                                  folder=self.folder())  # fmt: skip


def client_for(cfg: DirectusConfig, factory=None):
    """The client for this site's Directus: scoped to the site when the Directus is shared."""
    raw = (factory or _default_client)(cfg.url, cfg.token)
    return SiteClient(raw, cfg.site_key) if cfg.site_key else raw


# ── setup: the layout and the demo author ───────────────────────────────────────────────────────────────────


def setup(
    sessions: sessionmaker[Session], ctx: TenantContext, admin_token: SecretValue, *, apply: bool,
    client_factory=None, store: SecretStore | None = None,
) -> list[str]:  # fmt: skip
    """Add the global layout to the site's Directus (only what is missing), and a demo author if there are no
    authors yet. With apply=False, only says what would be done."""
    with tenant_session(sessions, ctx) as s:
        url = settings.get(s, URL_SETTING)
        key = settings.get(s, SITE_KEY_SETTING) or None
    if not url:
        raise DirectusError(0, f"set {URL_SETTING} first")
    client = (client_factory or _default_client)(url, admin_token)
    if key:
        client = SiteClient(client, key)
    existing = client.existing_layout()
    steps = plan(existing, shared=bool(key))
    done = [str(step) for step in steps]
    # Updates to live articles are reviewed as content versions (newspilot.followups): Articles needs versioning on.
    versioning_off = ARTICLES in existing and not (
        (client.request("GET", f"/collections/{ARTICLES}") or {}).get("meta") or {}
    ).get("versioning")
    if versioning_off:
        done.append(f"turn on content versioning for {ARTICLES} (updates to live articles are reviewed as versions)")
    if apply:
        for step in steps:
            if step.kind == "collection":
                client.request("POST", "/collections", json=step.payload)
            elif step.kind == "field":
                client.request("POST", f"/fields/{step.collection}", json=step.payload)
            else:
                client.request("POST", "/relations", json=step.payload)
        if versioning_off:
            client.request("PATCH", f"/collections/{ARTICLES}", json={"meta": {"versioning": True}})
    if not (client.items(AUTHORS, fields="id", limit=1) if AUTHORS in client.existing_layout() else []):
        done.append(f"add the demo author {DEMO_AUTHOR['name']!r} (rename it to a real person before publishing)")
        if apply:
            item = client.create(AUTHORS, DEMO_AUTHOR)
            with tenant_session(sessions, ctx) as s:
                s.add(Author(tenant_id=ctx.tenant_id, external_id=str(item["id"]), name=DEMO_AUTHOR["name"],
                             slug=DEMO_AUTHOR["slug"], is_default=True, is_demo=True))  # fmt: skip
                audit.record(s, "author.demo_seeded", target_type="author", target_id=str(item["id"]))
    return done


# ── NewsPilot AI's own Directus user ─────────────────────────────────────────────────────────────────────────

ENGINE_NAME = "NewsPilot AI"
# Exactly what the engine does in Directus, and nothing more: it never deletes, and never changes the layout.
ENGINE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    ARTICLES: ("create", "read", "update"),
    CATEGORIES: ("create", "read"),  # the admin panel adds categories
    AUTHORS: ("read",),
    PAGES: ("read",),  # the website's fixed pages
    "directus_files": ("create", "read"),  # licensed images and the logo; the website shows published files
    "directus_folders": ("create", "read"),  # a folder per site, in a Directus shared by several sites
    "directus_versions": ("create", "read", "update"),  # updates to live articles, for an editor to promote
}


def login(url: str, email: str, password: SecretValue, http: httpx.Client | None = None) -> SecretValue:
    """Sign in as a Directus admin, for setup only. The short-lived token is used once and never stored."""
    check_address(url)
    client = http or httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    r = client.post(url.rstrip("/") + "/auth/login", json={"email": email, "password": password.reveal()})
    if r.status_code >= 400:
        raise DirectusError(r.status_code, "Directus did not accept that admin email and password")
    return SecretValue(str(r.json()["data"]["access_token"]))


def engine_user(client, email: str) -> SecretValue:
    """Create (or bring up to date) the Directus user NewsPilot AI works as, with only ENGINE_PERMISSIONS, and give
    it a new static token. Uses an admin client. Running it again keeps the user and replaces its token."""
    found = client.request("GET", "/policies", params={"filter[name][_eq]": ENGINE_NAME, "fields": "id", "limit": 1})
    about = "Used by the NewsPilot AI engine: it saves drafts, versions and files. Not for people."
    policy = found[0]["id"] if found else client.request("POST", "/policies", json={
        "name": ENGINE_NAME, "icon": "smart_toy", "admin_access": False, "app_access": False,
        "description": about})["id"]  # fmt: skip
    have = {(p["collection"], p["action"]) for p in client.request("GET", "/permissions", params={
        "filter[policy][_eq]": policy, "fields": "collection,action", "limit": -1}) or []}  # fmt: skip
    missing = [{"policy": policy, "collection": c, "action": a, "fields": ["*"]}
               for c, actions in ENGINE_PERMISSIONS.items() for a in actions if (c, a) not in have]  # fmt: skip
    if missing:
        client.request("POST", "/permissions", json=missing)
    found = client.request("GET", "/roles", params={"filter[name][_eq]": ENGINE_NAME, "fields": "id", "limit": 1})
    if found:
        role = found[0]["id"]
        linked = client.request("GET", "/access", params={
            "filter[role][_eq]": role, "filter[policy][_eq]": policy, "fields": "id", "limit": 1})  # fmt: skip
        if not linked:
            client.request("POST", "/access", json={"role": role, "policy": policy})
    else:
        role = client.request("POST", "/roles", json={"name": ENGINE_NAME, "icon": "smart_toy",
                                                      "policies": [{"policy": policy}]})["id"]  # fmt: skip
    token = SecretValue(secrets.token_urlsafe(32))
    found = client.request("GET", "/users", params={"filter[email][_eq]": email, "fields": "id", "limit": 1})
    if found:
        client.request("PATCH", f"/users/{found[0]['id']}", json={"token": token.reveal(), "role": role,
                                                                 "status": "active"})  # fmt: skip
    else:
        client.request("POST", "/users", json={"first_name": "NewsPilot", "last_name": "AI", "email": email,
                                               "role": role, "token": token.reveal(), "status": "active"})  # fmt: skip
    return token


# ── reading categories and authors ──────────────────────────────────────────────────────────────────────────


@dataclass
class SyncResult:
    categories: int = 0
    authors: int = 0
    errors: list[str] = field(default_factory=list)


def sync(sessions, ctx: TenantContext, client) -> SyncResult:
    """Mirror the site's categories and authors from Directus. Anything removed there becomes inactive here."""
    cats = client.items(CATEGORIES, fields="id,name,slug,description")
    people = client.items(AUTHORS, fields="id,name,slug")
    out = SyncResult()
    with tenant_session(sessions, ctx) as s:
        seen = set()
        for c in cats:
            slug = str(c.get("slug") or "").strip().lower()
            try:
                cat = categories.upsert(s, slug=slug, name=str(c.get("name") or slug), external_id=str(c["id"]),
                                        description=c.get("description") or None)  # fmt: skip
            except ValueError as e:
                out.errors.append(f"category {c.get('id')}: {e}")
                continue
            cat.active = True
            seen.add(cat.id)
            out.categories += 1
        s.execute(update(Category).where(Category.id.not_in(seen)).values(active=False))

        known = {a.external_id: a for a in s.scalars(select(Author))}
        present = set()
        for p in people:
            ext, name = str(p["id"]), str(p.get("name") or "").strip()
            if not name:
                continue
            present.add(ext)
            a = known.get(ext)
            if a is None:
                a = Author(tenant_id=ctx.tenant_id, external_id=ext, name=name)
                s.add(a)
            renamed = a.is_demo and (name != DEMO_AUTHOR["name"])
            a.name, a.slug, a.active, a.updated_at = name, p.get("slug"), True, func.now()
            if renamed:
                a.is_demo = False
                audit.record(s, "author.demo_renamed", target_type="author", target_id=ext, details={"name": name})
            out.authors += 1
        for ext, a in known.items():
            if ext not in present:
                a.active = False
        s.flush()
        active = [a for a in s.scalars(select(Author).where(Author.active.is_(True)))]
        if len(active) == 1 and not active[0].is_default and not any(a.is_default for a in known.values()):
            active[0].is_default = True  # the only author is the default
        s.execute(
            insert(TenantSchedule)
            .values(tenant_id=ctx.tenant_id, last_cms_sync_at=func.now())
            .on_conflict_do_update(index_elements=["tenant_id"], set_={"last_cms_sync_at": func.now()})
        )
    return out


def sync_due(session: Session) -> bool:
    ctx = current_context(session)
    last = session.scalar(select(TenantSchedule.last_cms_sync_at).where(TenantSchedule.tenant_id == ctx.tenant_id))
    return last is None or session.scalar(select(func.now())) - last >= dt.timedelta(minutes=CMS_SYNC_MINUTES)


# ── authors and bylines ─────────────────────────────────────────────────────────────────────────────────────


def byline(session: Session, category_id) -> Author | None:
    """The category's author if it has one, else the site's default author."""
    if category_id:
        cat = session.get(Category, category_id)
        if cat is not None and cat.author_id:
            a = session.get(Author, cat.author_id)
            if a is not None and a.active:
                return a
    return session.scalars(select(Author).where(Author.is_default.is_(True), Author.active.is_(True))).first()


def set_default_author(session: Session, author_slug: str) -> Author:
    a = _author(session, author_slug)
    session.execute(update(Author).where(Author.is_default.is_(True)).values(is_default=False))
    session.flush()
    a.is_default = True
    audit.record(session, "author.default", target_type="author", target_id=a.external_id)
    return a


def set_category_author(session: Session, category_slug: str, author_slug: str | None) -> Category:
    cat = categories.by_slug(session, category_slug)
    if cat is None:
        raise LookupError(f"no category {category_slug!r}")
    cat.author_id = _author(session, author_slug).id if author_slug else None
    audit.record(session, "category.author", target_type="category", target_id=cat.slug,
                 details={"author": author_slug})  # fmt: skip
    return cat


def _author(session: Session, slug_or_id: str) -> Author:
    current_context(session)
    a = session.scalars(
        select(Author).where((Author.slug == slug_or_id) | (Author.external_id == slug_or_id), Author.active.is_(True))
    ).first()
    if a is None:
        raise LookupError(f"no active author {slug_or_id!r} (authors come from Directus; run newspilot directus sync)")
    return a


# ── sending articles ────────────────────────────────────────────────────────────────────────────────────────


def slugify(title: str, fallback: str) -> str:
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:80].rstrip("-")
    return slug if len(slug) >= 3 else fallback


def _unique_slug(client, base: str) -> str:
    slug = base
    for n in range(2, 50):
        if not client.items(ARTICLES, fields="id", limit=1, **{"filter[slug][_eq]": slug}):
            return slug
        slug = f"{base}-{n}"
    raise DirectusError(0, f"no free address for {base!r}")


def _ext(value: str | None):
    return int(value) if value and value.isdigit() else value


def _clip(text: str | None, n: int) -> str | None:
    text = " ".join((text or "").split())
    return (text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…") or None


def _item(session: Session, article: Article, rev: ArticleRevision, author: Author | None) -> dict[str, Any]:
    cat = session.get(Category, article.category_id) if article.category_id else None
    sources = []
    if article.lead_id:
        for r in session.scalars(select(ResearchSource).where(ResearchSource.lead_id == article.lead_id)):
            sources.append(
                {"title": r.title or r.outlet_name or r.outlet, "url": r.url, "outlet": r.outlet_name or r.outlet}
            )
    return {
        "title": rev.title,
        "short_description": rev.standfirst,
        "content": rev.body_html,
        "category": _ext(cat.external_id) if cat and cat.external_id else None,
        "author": _ext(author.external_id) if author else None,
        "meta_description": _clip(rev.standfirst, 160),
        "sources": sources,
        "newspilot_id": str(article.id),
        **images.directus_fields(images.current(session, article.id)),
    }


@dataclass
class PublishResult:
    configured: bool = True
    drafts: int = 0
    published: int = 0
    approved_in_cms: int = 0
    edited_in_cms: int = 0
    taken_down: int = 0
    put_back: int = 0
    waiting: int = 0
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def _norm(text: str | None) -> str:
    return " ".join((text or "").split())


def _changed(rev: ArticleRevision, item: dict[str, Any]) -> bool:
    return (
        _norm(rev.title) != _norm(item.get("title"))
        or _norm(rev.standfirst) != _norm(item.get("short_description"))
        or _norm(rev.body_html) != _norm(item.get("content"))
    )


def run(
    sessions: sessionmaker[Session], ctx: TenantContext, *, client_factory=None, store: SecretStore | None = None,
    slack_factory=None,
) -> PublishResult:  # fmt: skip
    """Send new articles to Directus and pick up what editors did there."""
    with tenant_session(sessions, ctx) as s:
        cfg = config(s, store)
        if cfg is None:
            return PublishResult(configured=False)
    client = client_for(cfg, client_factory)
    out = PublishResult()
    account = client.me()  # NewsPilot's own Directus user: its changes are never a person's approval
    _send_new(sessions, ctx, client, cfg, out)
    _send_updates(sessions, ctx, client, cfg, out)
    _watch(sessions, ctx, client, account, cfg, out)
    for notice in out.notices:
        slack.notify(sessions, ctx, notice, client_factory=slack_factory, store=store)
    return out


def _send_new(sessions, ctx, client, cfg: DirectusConfig, out: PublishResult) -> None:
    with tenant_session(sessions, ctx) as s:
        sent = select(ArticlePublication.article_id)
        # Wait for the first image search (newspilot.images), but never more than IMAGE_WAIT_MINUTES.
        searched = select(ArticleImageState.article_id)
        ids = list(
            s.scalars(
                select(Article.id)
                .where(
                    # With approval outside Directus, a draft waits there (in the engine) until a person approves it.
                    Article.status.in_(("approved",) if cfg.review == "outside" else ("in_review", "approved")),
                    Article.id.not_in(sent),
                    or_(Article.id.in_(searched), Article.created_at < func.now() - IMAGE_WAIT),
                )
                .order_by(Article.created_at)
                .limit(PER_PASS)
            )
        )
    for article_id in ids:
        try:
            _send_one(sessions, ctx, client, cfg, article_id, out)
        except workflow.PublishLimitReached:
            out.waiting += 1  # stays approved; tried again on the next pass
        except (DirectusError, httpx.HTTPError) as e:
            out.errors.append(f"directus: article {article_id}: {e}")
            if isinstance(e, httpx.HTTPError) or (isinstance(e, DirectusError) and e.status in (0, 401, 403)):
                return  # the same problem would repeat for every article


def _send_one(sessions, ctx, client, cfg, article_id, out: PublishResult) -> None:
    with tenant_session(sessions, ctx) as s:
        article = s.get(Article, article_id)
        rev = s.get(ArticleRevision, article.current_revision_id)
        author = byline(s, article.category_id)
        data = _item(s, article, rev, author)
        status = article.status
    data["slug"] = _unique_slug(client, slugify(data["title"], f"article-{str(article_id)[:8]}"))
    title = data["title"]
    warning = ""
    if author is None:
        warning = " It has no author: set a default author (newspilot author default)."
    elif author.is_demo:
        warning = f" Its byline is still the demo author: rename {author.name!r} in Directus to a real person."
        LOG.warning("site %s: article %s goes out under the demo author", ctx.tenant_id, article_id)

    if status == "in_review":  # "human" mode: a draft for an editor
        item = client.create(ARTICLES, {**data, "status": "draft"})
        with tenant_session(sessions, ctx) as s:
            _record(s, ctx, article_id, rev.id, item, "draft", author)
        out.drafts += 1
        link = f"{cfg.url.rstrip('/')}/admin/content/{ARTICLES}/{item['id']}"
        out.notices.append(f"Article ready for review in Directus: *{slack.escape(title)}*\n{link}\n"
                           "Tick the checklist and publish it there to approve it." + warning)  # fmt: skip
        return

    # Approved (auto mode, or a person approved it here): publish. mark_published comes first, in the same
    # transaction, so a publishing limit or a refusal means nothing goes out.
    with tenant_session(sessions, ctx) as s:
        art = workflow.mark_published(s, article_id)
        data.update(status="published", ai_disclosure=art.disclosure, published_at=_now_iso(),
                    review_checklist=[])  # fmt: skip
        item = client.create(ARTICLES, data)
        _record(s, ctx, article_id, rev.id, item, "published", author)
    out.published += 1
    if warning:
        out.notices.append(f"Published: *{slack.escape(title)}*." + warning)


def _send_updates(sessions, ctx, client, cfg: DirectusConfig, out: PublishResult) -> None:
    """Updates to articles already in Directus (newspilot.followups), once their new text passed its check.
    Auto mode (approved): the live item is updated. Human mode (in review): the update is saved as a content version
    of the live item, for an editor to compare and promote; promoting it is their approval (see _changed_in_cms)."""
    with tenant_session(sessions, ctx) as s:
        checked = (
            select(ArticleCheck.revision_id)
            .where(ArticleCheck.article_id == Article.id, ArticleCheck.outcome == "passed")
            .correlate(Article)
        )
        rows = s.execute(
            select(Article.id, ArticlePublication.external_id, ArticlePublication.update_version, Article.status)
            .join(ArticlePublication, ArticlePublication.article_id == Article.id)
            .where(
                Article.status.in_(("approved",) if cfg.review == "outside" else ("in_review", "approved")),
                ArticlePublication.remote_status == "published",
                ArticlePublication.sent_revision_id != Article.current_revision_id,
                Article.current_revision_id.in_(checked),
            )
            .limit(PER_PASS)
        ).all()
    for article_id, item_id, version_id, status in rows:
        try:
            if status == "approved":
                with tenant_session(sessions, ctx) as s:
                    art = workflow.mark_published(s, article_id)
                    rev = s.get(ArticleRevision, art.current_revision_id)
                    client.update(ARTICLES, item_id, {
                        "title": rev.title, "short_description": rev.standfirst, "content": rev.body_html,
                        "content_updated": _now_iso(), "ai_disclosure": art.disclosure,
                    })  # fmt: skip
                    s.execute(update(ArticlePublication).where(ArticlePublication.article_id == article_id)
                              .values(sent_revision_id=rev.id, synced_at=func.now()))  # fmt: skip
                out.published += 1
                continue
            with tenant_session(sessions, ctx) as s:
                rev = s.get(ArticleRevision, s.get(Article, article_id).current_revision_id)
                changes = {"title": rev.title, "short_description": rev.standfirst, "content": rev.body_html,
                           "content_updated": _now_iso()}  # fmt: skip
                rev_id, title = rev.id, rev.title
            version_id = client.save_version(ARTICLES, item_id, version_id, changes)
            with tenant_session(sessions, ctx) as s:
                pending = {"sent_revision_id": rev_id, "update_version": version_id, "synced_at": func.now()}
                s.execute(
                    update(ArticlePublication).where(ArticlePublication.article_id == article_id).values(**pending)
                )
            out.drafts += 1
            link = f"{cfg.url.rstrip('/')}/admin/content/{ARTICLES}/{item_id}"
            out.notices.append(
                f"An update is ready for review in Directus: *{slack.escape(title)}*\n{link}\n"
                'Open the version "NewsPilot AI update", compare it, and promote it to approve.'
            )
        except workflow.PublishLimitReached:
            out.waiting += 1
        except (DirectusError, httpx.HTTPError) as e:
            hint = ""
            if isinstance(e, DirectusError) and "versioning" in str(e).lower():
                hint = " Turn on content versioning for Articles: run `newspilot directus setup --apply` again."
            out.errors.append(f"directus: update of article {article_id}: {e}{hint}")


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _record(s: Session, ctx, article_id, revision_id, item, status, author) -> None:
    s.add(
        ArticlePublication(
            article_id=article_id, tenant_id=ctx.tenant_id, target="directus", external_id=str(item["id"]),
            slug=str(item.get("slug") or ""), sent_revision_id=revision_id, remote_status=status,
            remote_updated_at=item.get("date_updated"),
        )
    )  # fmt: skip
    s.execute(update(Article).where(Article.id == article_id).values(author_id=author.id if author else None))
    audit.record(s, "article.sent_to_cms", target_type="article", target_id=str(article_id),
                 details={"directus_id": str(item["id"]), "status": status})  # fmt: skip


# ── watching what editors do in Directus ────────────────────────────────────────────────────────────────────


def _watch(sessions, ctx, client, account: str, cfg, out: PublishResult) -> None:
    with tenant_session(sessions, ctx) as s:
        rows = s.execute(
            select(ArticlePublication.article_id, ArticlePublication.external_id, ArticlePublication.remote_updated_at)
            .join(Article, Article.id == ArticlePublication.article_id)
            .where(Article.status.in_(WATCHED),
                   ArticlePublication.remote_status != "deleted")
            .order_by(ArticlePublication.synced_at)
            .limit(100)
        ).all()  # fmt: skip
    if not rows:
        return
    by_ext = {ext: (aid, seen) for aid, ext, seen in rows}
    try:
        items = client.items(ARTICLES, fields=READ_FIELDS, **{"filter[id][_in]": ",".join(by_ext)})
    except (DirectusError, httpx.HTTPError) as e:
        out.errors.append(f"directus: {e}")
        return
    found = {str(i["id"]): i for i in items}
    for ext, (article_id, seen) in by_ext.items():
        item = found.get(ext)
        try:
            if item is None:
                _deleted(sessions, ctx, article_id, out)
            elif item.get("date_updated") != seen:
                _changed_in_cms(sessions, ctx, client, account, article_id, item, out)
        except (DirectusError, httpx.HTTPError) as e:
            out.errors.append(f"directus: article {article_id}: {e}")


def _person(item: dict[str, Any], account: str) -> str | None:
    who = item.get("user_updated")
    who = who.get("id") if isinstance(who, dict) else who
    return str(who) if who and str(who) != account else None


def _save(s: Session, article_id, item: dict[str, Any], **values) -> None:
    s.execute(
        update(ArticlePublication)
        .where(ArticlePublication.article_id == article_id)
        .values(remote_updated_at=item.get("date_updated"), synced_at=func.now(), **values)
    )


def _deleted(sessions, ctx, article_id, out: PublishResult) -> None:
    with tenant_session(sessions, _as(ctx, "system:directus")) as s:
        art = s.get(Article, article_id)
        if art.status == "published":
            workflow.unpublish(s, article_id, "deleted in Directus")
            out.taken_down += 1
        else:
            workflow.reject(s, article_id, "deleted in Directus")
        s.execute(update(ArticlePublication).where(ArticlePublication.article_id == article_id)
                  .values(remote_status="deleted", synced_at=func.now()))  # fmt: skip


def _as(ctx: TenantContext, actor: str) -> TenantContext:
    return TenantContext(ctx.tenant_id, actor=actor)


def _put_back(client, sessions, ctx, article_id, item, why: str, out: PublishResult) -> None:
    """Undo a publish the engine cannot accept as a person's approval, and tell the editors."""
    updated = client.update(ARTICLES, str(item["id"]), {"status": "draft"})
    with tenant_session(sessions, ctx) as s:
        _save(s, article_id, updated or item, remote_status="draft", last_error=why)
        audit.record(s, "article.cms_publish_refused", target_type="article", target_id=str(article_id),
                     details={"why": why})  # fmt: skip
    out.put_back += 1
    out.notices.append(f"Put back to draft in Directus: *{slack.escape(item.get('title') or '')}*. {why}")


def _changed_in_cms(sessions, ctx, client, account: str, article_id, item, out: PublishResult) -> None:
    status = item.get("status")
    person = _person(item, account)
    with tenant_session(sessions, ctx) as s:
        art = s.get(Article, article_id)
        engine_status = art.status
        rev = s.get(ArticleRevision, art.current_revision_id)
        edited = _changed(rev, item)

    if status == "published":
        if engine_status == "published" and not edited:
            with tenant_session(sessions, ctx) as s:
                _save(s, article_id, item, remote_status="published")
            return
        if person is None and engine_status == "published":  # live already: leave it, but say so
            out.errors.append(f"directus: article {article_id} was edited with NewsPilot AI's own account; "
                              "the edit is not recorded as a person's")  # fmt: skip
            with tenant_session(sessions, ctx) as s:
                _save(s, article_id, item, remote_status="published")
            return
        if person is None:
            _put_back(client, sessions, ctx, article_id, item,
                      "It was published or edited with NewsPilot AI's own Directus account, not by a person. "
                      "An editor has to publish it from their own account.", out)  # fmt: skip
            return
        ticked = item.get("review_checklist") or []
        checklist = {name: name in ticked for name in REVIEW_CHECKLIST}
        actor = f"user:directus:{person}"
        try:
            with tenant_session(sessions, _as(ctx, actor)) as s:
                if edited:
                    workflow.add_revision(s, article_id, title=item.get("title") or rev.title,
                                          standfirst=item.get("short_description"),
                                          body_html=item.get("content") or "", origin="human_edit")  # fmt: skip
                art = s.get(Article, article_id)
                if art.status == "in_review":
                    workflow.approve(s, article_id, art.current_revision_id, checklist, note="published in Directus")
                art = workflow.mark_published(s, article_id, override_limits=True)  # the editor chose to publish
                _save(s, article_id, item, remote_status="published", last_error=None,
                      sent_revision_id=art.current_revision_id, update_version=None)  # fmt: skip
                disclosure = art.disclosure
        except workflow.ApprovalError as e:
            missing = ", ".join(n.replace("_", " ") for n in REVIEW_CHECKLIST if not checklist[n])
            why = f"Tick the whole checklist before publishing (missing: {missing})." if missing else str(e)
            _put_back(client, sessions, ctx, article_id, item, why, out)
            return
        if engine_status == "published":
            out.edited_in_cms += 1
        else:
            out.approved_in_cms += 1
        try:  # what readers are told; the approval is already saved
            update_fields: dict[str, Any] = {"ai_disclosure": disclosure}
            if not item.get("published_at"):  # editors rarely fill it in; the website and feeds need it
                update_fields["published_at"] = _now_iso()
            client.update(ARTICLES, str(item["id"]), update_fields)
        except (DirectusError, httpx.HTTPError) as e:
            out.errors.append(f"directus: could not set ai_disclosure on {item['id']}: {e}")
        return

    actor = f"user:directus:{person}" if person else "system:directus"
    with tenant_session(sessions, _as(ctx, actor)) as s:
        if engine_status == "published" and status in ("draft", "archived"):
            workflow.unpublish(s, article_id, f"set to {status} in Directus")
            out.taken_down += 1
        elif engine_status in ("in_review", "approved") and status == "archived":
            workflow.reject(s, article_id, "archived in Directus")
        _save(s, article_id, item, remote_status=str(status or "unknown"))
