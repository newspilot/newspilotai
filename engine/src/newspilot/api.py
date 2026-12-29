# SPDX-License-Identifier: AGPL-3.0-only
"""The read-only articles API: a site's published articles as JSON, for automation tools (n8n, Zapier, scripts)
and other websites or apps. Served by `newspilot serve` at /api/v1 on the site's own address.

- **Keys** belong to a site and are made and revoked by an admin in the admin panel (API keys). A key is shown once;
  only its SHA-256 hash is kept, with its first characters so people can tell keys apart. A key reads the site's
  published articles and nothing else: there is no way to write, approve or publish through the API, so human
  approval stays where it is.
- **What it returns** is what the engine published: live articles only, in the version that was approved and
  published, with the same AI disclosure readers see. Articles added straight in Directus, and edits made there,
  aren't in it; Directus's own API has those.
- **The changes feed**: each live article's published state is kept as a fingerprint in article_feed, with the
  number of its latest change. Comparing it with the live articles gives the changes (published, updated, taken
  down) in order, which /api/v1/changes returns after a cursor. Automation tools poll it.
- The JSON matches NewsPilot AI Cloud's /api/v1, so the same client works with both.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
import threading
import time
import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from newspilot import audit, settings
from newspilot.db.models import (
    ApiKey,
    Article,
    ArticleFeed,
    ArticleImage,
    ArticlePublication,
    ArticleRevision,
    Author,
    Category,
    ResearchSource,
    Tenant,
)
from newspilot.linking import site_base
from newspilot.tenancy import current_context
from newspilot.website import sanitize

KEY_PREFIX = "npk_"
MAX_KEYS = 10  # live keys per site
RATE_LIMIT = 1200  # requests per key per hour
PAGE_MAX = 50
DISCLOSURE = {
    True: "This article was written with AI and published automatically. No editor reviewed it before it went live.",
    False: "This article was written with AI, then read and approved by an editor before it was published.",
}


class ApiError(ValueError):
    """A request the API can't answer as asked (HTTP 400); the message says why."""


class NotFound(LookupError):
    pass


class Unauthorised(Exception):
    """No key, a wrong or revoked key, or too many requests. The message says which."""

    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


class _Hourly:
    """At most `limit` requests per key in a rolling hour, in this process."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Count a request; True when it is over the limit."""
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._hits.get(key, []) if now - t < 3600]
            over = len(recent) >= self.limit
            if not over:
                recent.append(now)
            self._hits[key] = recent
            if len(self._hits) > 10000:
                self._hits = {key: recent}
            return over


LIMITER = _Hourly(RATE_LIMIT)


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _iso(value: dt.datetime | None) -> str | None:
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z") if value else None


# ── keys ────────────────────────────────────────────────────────────────────────────────────────────────────


def list_keys(session: Session) -> list[ApiKey]:
    return list(session.scalars(select(ApiKey).where(ApiKey.revoked_at.is_(None)).order_by(ApiKey.created_at)))


def create_key(session: Session, name: str) -> tuple[ApiKey, str]:
    """A new key for the session's site. Returns the row and the key itself, which is never shown again."""
    name = " ".join((name or "").split())[:80]
    if not name:
        raise ApiError("Give the key a name, such as the tool that will use it.")
    if len(list_keys(session)) >= MAX_KEYS:
        raise ApiError(f"A site can have up to {MAX_KEYS} keys. Revoke one you no longer use first.")
    ctx = current_context(session)
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    row = ApiKey(tenant_id=ctx.tenant_id, name=name, prefix=key[:12], hash=_hash(key), created_by=ctx.actor)
    session.add(row)
    session.flush()
    audit.record(session, "api_key.created", target_type="api_key", target_id=str(row.id), details={"name": name})
    return row, key


def revoke_key(session: Session, key_id: uuid.UUID) -> None:
    row = session.get(ApiKey, key_id)
    if row is None or row.revoked_at is not None:
        raise NotFound("That key was already revoked.")
    row.revoked_at = dt.datetime.now(dt.UTC)
    audit.record(session, "api_key.revoked", target_type="api_key", target_id=str(row.id), details={"name": row.name})


def authenticate(session: Session, header: str | None) -> ApiKey:
    """The key an API request was made with, from its "Authorization: Bearer <key>" header, for the session's site."""
    scheme, _, key = (header or "").strip().partition(" ")
    key = key.strip()
    if scheme.lower() != "bearer" or not key.startswith(KEY_PREFIX) or len(key) > 100:
        raise Unauthorised('Send your API key as "Authorization: Bearer npk_...".')
    row = session.scalars(select(ApiKey).where(ApiKey.hash == _hash(key), ApiKey.revoked_at.is_(None))).first()
    if row is None:
        raise Unauthorised("This API key isn't valid for this site (it may have been revoked).")
    if LIMITER.hit(str(row.id)):
        raise Unauthorised(f"Too many requests: up to {RATE_LIMIT} an hour per key.", 429)
    now = dt.datetime.now(dt.UTC)
    if row.last_used_at is None or now - row.last_used_at > dt.timedelta(minutes=5):
        row.last_used_at = now
    return row


# ── articles ────────────────────────────────────────────────────────────────────────────────────────────────


def _live():
    return Article.status == "published"


def _full(session: Session, ids: list[uuid.UUID] | None = None, *, page: int = 1,
          limit: int = 20) -> tuple[list[dict], bool]:  # fmt: skip
    """Live articles as the API returns them: these ids, or a page of all of them, newest first."""
    tenant_id = current_context(session).tenant_id
    q = (
        select(Article, ArticleRevision, Category, Author, ArticlePublication.slug)
        .join(ArticleRevision, ArticleRevision.id == Article.published_revision_id)
        .outerjoin(Category, Category.id == Article.category_id)
        .outerjoin(Author, Author.id == Article.author_id)
        .outerjoin(ArticlePublication, ArticlePublication.article_id == Article.id)
        .where(_live())
    )
    if ids is not None:
        q = q.where(Article.id.in_(ids))
    else:
        q = q.order_by(Article.first_published_at.desc(), Article.id).offset((page - 1) * limit).limit(limit + 1)
    rows = session.execute(q).all()
    more = ids is None and len(rows) > limit
    rows = rows[:limit] if ids is None else rows
    article_ids = [a.id for a, *_ in rows]
    leads = [a.lead_id for a, *_ in rows if a.lead_id]
    found = session.scalars(select(ResearchSource).where(ResearchSource.lead_id.in_(leads))
                            .order_by(ResearchSource.fetched_at)).all() if leads else []  # fmt: skip
    by_lead: dict[uuid.UUID, list[dict]] = {}
    for x in found:
        if x.url.startswith(("https://", "http://")):
            by_lead.setdefault(x.lead_id, []).append({"url": x.url, "outlet": x.outlet_name or x.outlet,
                                                      "title": x.title})  # fmt: skip
    current = select(ArticleImage).where(ArticleImage.article_id.in_(article_ids), ArticleImage.status == "current")
    pics = {i.article_id: i for i in session.scalars(current)} if article_ids else {}
    base = site_base(session, tenant_id)
    language = settings.get(session, "site.language")
    out = []
    for a, rev, cat, author, slug in rows:
        auto = a.disclosure == "not_human_reviewed"
        url = None
        if base and slug:
            url = f"{base}/{cat.slug}/{slug}" if cat and cat.slug else f"{base}/article/{slug}"
        out.append({
            "id": str(a.id), "slug": slug or None, "title": rev.title, "standfirst": rev.standfirst or "",
            "body_html": sanitize.clean(rev.body_html), "language": language,
            "section": {"slug": cat.slug, "name": cat.name} if cat else None,
            "author": {"slug": author.slug, "name": author.name} if author and not author.is_demo else None,
            "image": _image(pics.get(a.id), base), "sources": by_lead.get(a.lead_id, []) if a.lead_id else [],
            "published_at": _iso(a.first_published_at), "updated_at": _iso(a.last_published_at or a.first_published_at),
            "reviewed_by_editor": not auto, "disclosure": DISCLOSURE[auto], "url": url,
        })  # fmt: skip
    return out, more


def _image(img: ArticleImage | None, base: str) -> dict | None:
    if img is None:
        return None
    if img.directus_file_id and base:
        url = f"{base}/media/{img.directus_file_id}"
    else:
        url = img.file_url if (img.file_url or "").startswith("https://") else None
    return {"url": url, "width": img.width, "height": img.height, "alt": img.alt, "credit": img.credit,
            "licence": img.licence, "licence_url": img.licence_url, "source_url": img.page_url,
            "ai": img.ai_generated}  # fmt: skip


def site_info(session: Session) -> dict:
    tenant_id = current_context(session).tenant_id
    t = session.get(Tenant, tenant_id)
    sections = session.scalars(select(Category).where(Category.active.is_(True)).order_by(Category.name)).all()
    authors = session.scalars(select(Author).where(Author.is_demo.is_(False), Author.active.is_(True))
                              .order_by(Author.name)).all()  # fmt: skip
    return {"id": str(t.id), "name": t.name, "language": settings.get(session, "site.language"),
            "timezone": settings.get(session, "site.timezone"),
            "sections": [{"slug": c.slug, "name": c.name} for c in sections],
            "authors": [{"slug": a.slug, "name": a.name} for a in authors],
            "publish_to": "own", "url": site_base(session, tenant_id) or None}  # fmt: skip


def list_articles(session: Session, page: int = 1, limit: int = 20) -> dict:
    page, limit = max(1, min(page, 1000)), max(1, min(limit, PAGE_MAX))
    items, more = _full(session, page=page, limit=limit)
    return {"articles": items, "page": page, "more": more}


def get_article(session: Session, article_id: str) -> dict:
    try:
        key = uuid.UUID(article_id)
    except ValueError:
        raise NotFound("Not found.") from None
    items, _ = _full(session, [key])
    if not items:
        raise NotFound("Not found.")  # never published, or taken down
    return items[0]


# ── the changes feed ────────────────────────────────────────────────────────────────────────────────────────


def _fingerprints(session: Session) -> dict[uuid.UUID, str]:
    """What readers see of each live article, as a short hash: a new version, section, byline or image changes it."""
    rows = session.execute(
        select(Article.id, Article.published_revision_id, Article.disclosure, Article.first_published_at,
               Category.slug, Category.name, Author.slug, Author.name, ArticlePublication.slug, ArticleImage.id)
        .outerjoin(Category, Category.id == Article.category_id)
        .outerjoin(Author, Author.id == Article.author_id)
        .outerjoin(ArticlePublication, ArticlePublication.article_id == Article.id)
        .outerjoin(ArticleImage, (ArticleImage.article_id == Article.id) & (ArticleImage.status == "current"))
        .where(_live())
    ).all()  # fmt: skip
    return {r[0]: hashlib.sha256(json.dumps([str(x) for x in r[1:]]).encode()).hexdigest()[:32] for r in rows}


def sync(session: Session) -> int:
    """Record what changed since the last look. Returns how many changes were recorded."""
    tenant_id = current_context(session).tenant_id
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"article_feed:{tenant_id}"))))
    now = _fingerprints(session)  # read under the lock, so two syncs can't cross
    known = {f.article_id: f for f in session.scalars(select(ArticleFeed))}
    changes = []
    for article_id, fp in now.items():
        f = known.get(article_id)
        if f is not None and f.live and f.fingerprint == fp:
            continue
        changes.append((article_id, fp, True, "article.updated" if f is not None and f.live else "article.published"))
    for article_id, f in known.items():
        if f.live and article_id not in now:
            changes.append((article_id, f.fingerprint, False, "article.unpublished"))
    for article_id, fp, live, kind in changes:
        seq = session.scalar(select(func.nextval("article_feed_seq")))
        values = {"fingerprint": fp, "live": live, "kind": kind, "seq": seq, "changed_at": func.now()}
        session.execute(insert(ArticleFeed).values(article_id=article_id, tenant_id=tenant_id, **values)
                        .on_conflict_do_update(index_elements=["article_id"], set_=values))  # fmt: skip
    return len(changes)


def changes(session: Session, after: str | int = 0, limit: int = 50) -> dict:
    """What changed after this cursor, oldest first; each article once, in its latest state."""
    try:
        cursor = max(0, int(after or 0))
    except ValueError:
        raise ApiError("after must be a cursor from an earlier answer (a number).") from None
    limit = max(1, min(int(limit or 50), PAGE_MAX))
    sync(session)
    rows = session.scalars(select(ArticleFeed).where(ArticleFeed.seq > cursor)
                           .order_by(ArticleFeed.seq).limit(limit + 1)).all()  # fmt: skip
    more = len(rows) > limit
    rows = rows[:limit]
    full = {uuid.UUID(a["id"]): a for a in _full(session, [r.article_id for r in rows if r.live])[0]}
    items = [{"cursor": str(r.seq), "type": r.kind, "id": str(r.article_id), "at": _iso(r.changed_at),
              "article": full.get(r.article_id) if r.live else None} for r in rows]  # fmt: skip
    return {"changes": items, "next": str(rows[-1].seq) if rows else str(cursor), "more": more}


# ── HTTP ────────────────────────────────────────────────────────────────────────────────────────────────────


def routes(sessions) -> list:
    """/api/v1 for `newspilot serve`. No CORS headers on purpose: a key belongs on a server or in an automation
    tool, never in a browser page where readers could copy it."""
    import os

    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from newspilot.tenancy import TenantContext, tenant_for_domain, tenant_id_for_slug, tenant_session

    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    def tenant_for(request: Request) -> uuid.UUID | None:
        host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower().rstrip(".")
        tenant_id = tenant_for_domain(sessions, host) if host else None
        if tenant_id is None and os.environ.get("NEWSPILOT_SITE"):
            tenant_id = tenant_id_for_slug(sessions, os.environ["NEWSPILOT_SITE"].strip())
        return tenant_id

    def number(request: Request, name: str, default: int) -> int:
        try:
            return int(request.query_params.get(name, default))
        except ValueError:
            return default

    def answer(fn, request: Request) -> tuple[dict, int]:
        tenant_id = tenant_for(request)
        if tenant_id is None:
            return {"error": "No site uses this address."}, 404
        try:
            with tenant_session(sessions, TenantContext(tenant_id, actor="api")) as s:
                authenticate(s, request.headers.get("authorization"))
            with tenant_session(sessions, TenantContext(tenant_id, actor="api")) as s:
                return fn(s, request), 200
        except Unauthorised as e:
            return {"error": str(e)}, e.status
        except NotFound:
            return {"error": "Not found."}, 404
        except ApiError as e:
            return {"error": str(e)}, 400

    def endpoint(fn):
        async def handle(request: Request) -> JSONResponse:
            body, status = await run_in_threadpool(answer, fn, request)
            return JSONResponse(body, status_code=status, headers=headers)

        return handle

    return [
        Route("/api/v1/site", endpoint(lambda s, r: site_info(s)), methods=["GET"]),
        Route("/api/v1/articles", endpoint(lambda s, r: list_articles(s, number(r, "page", 1), number(r, "limit", 20))),
              methods=["GET"]),
        Route("/api/v1/articles/{article}", endpoint(lambda s, r: get_article(s, r.path_params["article"])),
              methods=["GET"]),
        Route("/api/v1/changes", endpoint(lambda s, r: changes(s, r.query_params.get("after", "0"),
                                                               number(r, "limit", 50))), methods=["GET"]),
    ]  # fmt: skip
