# SPDX-License-Identifier: AGPL-3.0-only
"""IndexNow: telling search engines (Bing, Yandex, Seznam, Naver and others) at once when an article on the site's
website is published, changed or taken down, so they visit it sooner.

The protocol needs a key that the website serves at /<key>.txt to prove the site is ours. It is not a secret (anyone
can read it there), so it is kept as the setting indexnow.code, made on first use. The worker's "indexnow" step sends
the addresses of articles that went live, changed or were taken down since its last run, if the site has a domain
and indexnow.enabled is on. A failed ping is tried again on the next pass; it never stops anything else.
"""

from __future__ import annotations

import logging
import secrets

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from newspilot import settings
from newspilot.db.models import Article, ArticlePublication, Category, Tenant, TenantSchedule
from newspilot.fetch import user_agent
from newspilot.tenancy import TenantContext, current_context, tenant_session

LOG = logging.getLogger("newspilot.indexnow")

ENDPOINT = "https://api.indexnow.org/indexnow"
CODE_SETTING = "indexnow.code"
MAX_URLS = 10000  # the protocol's limit per request


def code(session: Session, *, create: bool = True) -> str | None:
    value = settings.get(session, CODE_SETTING)
    if not value and create:
        value = secrets.token_hex(16)
        settings.put(session, CODE_SETTING, value)
    return value


def changed_urls(session: Session, since) -> list[str]:
    ctx = current_context(session)
    tenant = session.get(Tenant, ctx.tenant_id)
    if not tenant or not tenant.domain:
        return []
    moved = or_(Article.last_published_at > since, and_(Article.status == "unpublished", Article.updated_at > since))
    rows = session.execute(
        select(ArticlePublication.slug, Category.slug)
        .join(Article, Article.id == ArticlePublication.article_id)
        .outerjoin(Category, Category.id == Article.category_id)
        .where(moved, ArticlePublication.slug != "")
        .limit(MAX_URLS)
    ).all()
    return [f"https://{tenant.domain}/{cat}/{slug}" if cat else f"https://{tenant.domain}/article/{slug}"
            for slug, cat in rows]  # fmt: skip


def run(sessions: sessionmaker[Session], ctx: TenantContext, *, http: httpx.Client | None = None) -> int:
    """Ping IndexNow with what changed since the last run. Returns the number of addresses sent."""
    with tenant_session(sessions, ctx) as s:
        tenant = s.get(Tenant, ctx.tenant_id)
        if not tenant.domain or not settings.get(s, "indexnow.enabled"):
            return 0
        since = s.scalar(select(TenantSchedule.last_indexnow_at).where(TenantSchedule.tenant_id == ctx.tenant_id))
        started = s.scalar(select(func.now()))
        if since is None:  # first run: start from now, rather than sending the whole archive
            _mark(s, ctx, started)
            return 0
        urls = changed_urls(s, since)
        key = code(s)
    if urls:
        payload = {"host": tenant.domain, "key": key, "keyLocation": f"https://{tenant.domain}/{key}.txt",
                   "urlList": urls}  # fmt: skip
        try:
            r = (http or httpx.Client(timeout=15)).post(ENDPOINT, json=payload, headers={"User-Agent": user_agent()})
        except httpx.HTTPError as e:
            LOG.warning("IndexNow not reached: %s", type(e).__name__)
            return 0  # tried again next pass
        if r.status_code >= 500 or r.status_code == 429:
            return 0
        if r.status_code >= 400:
            LOG.warning("IndexNow refused the ping: HTTP %s", r.status_code)
    with tenant_session(sessions, ctx) as s:
        _mark(s, ctx, started)
    return len(urls)


def _mark(s: Session, ctx, when) -> None:
    s.execute(
        insert(TenantSchedule)
        .values(tenant_id=ctx.tenant_id, last_indexnow_at=when)
        .on_conflict_do_update(index_elements=["tenant_id"], set_={"last_indexnow_at": when})
    )
