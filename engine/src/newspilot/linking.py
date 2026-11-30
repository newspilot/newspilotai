# SPDX-License-Identifier: AGPL-3.0-only
"""Internal links: links between a site's own articles, so readers (and search engines) find related stories.

Two steps of the worker, both on when the site's links.internal setting is on:

- **Forward links** (step "links", right after drafting, before the quality check): a new article gets up to
  links.max_internal links to the site's published articles whose headline it mentions. The words never change:
  an existing phrase becomes the link text. Recorded as its own revision (origin "internal_links").
- **Backlinks** (step "backlinks", after publishing): for an article published in the last BACKLINK_DAYS days, up to
  BACKLINKS_PER_ARTICLE older live articles that mention its headline get a link to it. This changes live
  articles, so it uses the one exception to "a change needs a new review": workflow.add_link_revision() adds links
  and nothing else (checked here, and again by the database), carrying the existing approval forward. The article
  in Directus is updated in the same transaction, so the CMS and the engine never disagree.

How a link is chosen, without an AI model: a phrase of 2 to 6 words from the other article's headline must appear
in a paragraph or list item (never a heading, never inside an existing link). Longer phrases win; each target is
linked once, each paragraph gets at most one new link, and no article links to itself.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit, directus, settings, workflow
from newspilot.db.models import (
    Article,
    ArticleLink,
    ArticleLinkState,
    ArticlePublication,
    ArticleRevision,
    Category,
    Tenant,
)
from newspilot.directus_schema import ARTICLES
from newspilot.tenancy import TenantContext, tenant_session

LOG = logging.getLogger("newspilot.linking")

CANDIDATES = 500  # newest live articles considered as link targets
BACKLINK_DAYS = 3
BACKLINKS_PER_ARTICLE = 3
PER_PASS = 10
MIN_WORDS, MAX_WORDS = 2, 6
# Short function words, ignored at the start and end of a phrase. English only: in other languages a phrase needs at
# least three words instead (see _phrases), which avoids weak anchors such as "of the".
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "after",
        "before",
        "over",
        "under",
        "new",
        "says",
        "said",
    ]
)
_BLOCK = re.compile(r"<(p|li)(\s[^>]*)?>(.*?)</\1>", re.I | re.S)
_SPLIT = re.compile(r"(<a\b.*?</a>|<[^>]+>)", re.I | re.S)


@dataclass(frozen=True)
class Target:
    article_id: uuid.UUID
    title: str
    url: str


def _words(text: str) -> list[str]:
    return re.findall(r"[\w'’-]+", text)


def _phrases(title: str, english: bool) -> list[str]:
    words = _words(title)
    out = []
    for n in range(min(MAX_WORDS, len(words)), MIN_WORDS - 1, -1):
        if not english and n < 3:
            continue
        for i in range(len(words) - n + 1):
            chunk = words[i : i + n]
            if english and (chunk[0].lower() in STOPWORDS or chunk[-1].lower() in STOPWORDS):
                continue
            if all(w.lower() in STOPWORDS for w in chunk) or sum(len(w) for w in chunk) < 8:
                continue
            out.append(" ".join(chunk))
    return out


def _link_once(body: str, phrase: str, url: str, used_blocks: set[int]) -> tuple[str, bool]:
    """Turn the first plain mention of phrase (in a paragraph or list item not linked yet) into a link."""
    pattern = re.compile(r"(?<![\w'’-])" + r"\s+".join(map(re.escape, phrase.split())) + r"(?![\w'’-])", re.I)
    for n, m in enumerate(_BLOCK.finditer(body)):
        if n in used_blocks:
            continue
        inner = m.group(3)
        parts = _SPLIT.split(inner)
        for k, part in enumerate(parts):
            if not part or part.startswith("<"):
                continue
            hit = pattern.search(part)
            if hit:
                anchor = f'<a href="{html.escape(url, quote=True)}">{hit.group(0)}</a>'
                parts[k] = part[: hit.start()] + anchor + part[hit.end() :]
                new_inner = "".join(parts)
                start, end = m.span(3)
                used_blocks.add(n)
                return body[:start] + new_inner + body[end:], True
    return body, False


def add_links(body: str, targets: list[Target], limit: int, english: bool) -> tuple[str, list[tuple[Target, str]]]:
    """body with up to limit new links to targets. Returns the new body and the (target, anchor) pairs added."""
    already = set(re.findall(r'href="([^"]*)"', body))
    options = []
    for t in targets:
        if t.url in already:
            continue
        for phrase in _phrases(t.title, english):
            options.append((len(phrase.split()), len(phrase), t, phrase))
    options.sort(key=lambda o: (-o[0], -o[1]))
    added: list[tuple[Target, str]] = []
    used_blocks: set[int] = set()
    linked: set[uuid.UUID] = set()
    for _, _, t, phrase in options:
        if len(added) >= limit:
            break
        if t.article_id in linked:
            continue
        body, ok = _link_once(body, phrase, t.url, used_blocks)
        if ok:
            linked.add(t.article_id)
            added.append((t, phrase))
    return body, added


# ── which articles can be linked to ─────────────────────────────────────────────────────────────────────────


def site_base(session: Session, tenant_id) -> str:
    tenant = session.get(Tenant, tenant_id)
    return f"https://{tenant.domain}" if tenant and tenant.domain else ""


def targets(session: Session, tenant_id, *, exclude: uuid.UUID | None = None) -> list[Target]:
    """Live articles with an address on the site, newest first."""
    base = site_base(session, tenant_id)
    rows = session.execute(
        select(Article.id, ArticleRevision.title, ArticlePublication.slug, Category.slug)
        .join(ArticleRevision, ArticleRevision.id == Article.published_revision_id)
        .join(ArticlePublication, ArticlePublication.article_id == Article.id)
        .outerjoin(Category, Category.id == Article.category_id)
        .where(Article.status == "published", ArticlePublication.slug != "")
        .order_by(Article.first_published_at.desc())
        .limit(CANDIDATES)
    ).all()
    return [
        Target(aid, title, f"{base}/{cat}/{slug}" if cat else f"{base}/article/{slug}")
        for aid, title, slug, cat in rows
        if aid != exclude
    ]


def own_link(session: Session, tenant_id):
    """allowed(url): True for an address of one of the site's own live articles."""
    urls = {t.url for t in targets(session, tenant_id)}
    return lambda url: url in urls


def _settings(session: Session) -> tuple[bool, int, bool]:
    lang = (settings.get(session, "site.language") or "en").lower()
    return (
        bool(settings.get(session, "links.internal")),
        int(settings.get(session, "links.max_internal")),
        lang.startswith("en"),
    )


# ── the two worker steps ────────────────────────────────────────────────────────────────────────────────────


@dataclass
class LinkResult:
    forward: int = 0
    backlinks: int = 0
    errors: list[str] = field(default_factory=list)


def _mark(s: Session, ctx, article_id, **values) -> None:
    state = s.get(ArticleLinkState, article_id)
    if state is None:
        state = ArticleLinkState(article_id=article_id, tenant_id=ctx.tenant_id)
        s.add(state)
    for k, v in values.items():
        setattr(state, k, v)


def forward(sessions: sessionmaker[Session], ctx: TenantContext) -> LinkResult:
    """Links in new drafts to the site's published articles."""
    out = LinkResult()
    with tenant_session(sessions, ctx) as s:
        on, limit, english = _settings(s)
        done = select(ArticleLinkState.article_id).where(ArticleLinkState.forward_at.is_not(None))
        ids = list(s.scalars(select(Article.id).where(Article.status == "draft", Article.id.not_in(done))
                             .order_by(Article.created_at).limit(PER_PASS)))  # fmt: skip
    for article_id in ids:
        with tenant_session(sessions, ctx) as s:
            if on:
                rev = s.get(ArticleRevision, s.get(Article, article_id).current_revision_id)
                body, added = add_links(rev.body_html, targets(s, ctx.tenant_id, exclude=article_id), limit, english)
                if added:
                    new = workflow.add_link_revision(s, article_id, body, allowed=own_link(s, ctx.tenant_id))
                    for t, anchor in added:
                        s.add(ArticleLink(tenant_id=ctx.tenant_id, from_article=article_id, to_article=t.article_id,
                                          anchor=anchor, kind="forward", revision_id=new.id))  # fmt: skip
                    out.forward += len(added)
            _mark(s, ctx, article_id, forward_at=func.now())
    return out


def backlinks(sessions: sessionmaker[Session], ctx: TenantContext, *, cms_factory=None, store=None) -> LinkResult:
    """Links to newly published articles, from older live articles that mention them."""
    out = LinkResult()
    with tenant_session(sessions, ctx) as s:
        on, limit, english = _settings(s)
        cfg = directus.config(s, store)
        done = select(ArticleLinkState.article_id).where(ArticleLinkState.backlinks_at.is_not(None))
        ids = list(s.scalars(
            select(Article.id).where(
                Article.status == "published", Article.id.not_in(done),
                Article.first_published_at > func.now() - dt.timedelta(days=BACKLINK_DAYS),
            ).order_by(Article.first_published_at).limit(PER_PASS)
        ))  # fmt: skip
    if not ids:
        return out
    cms = (cms_factory or directus.DirectusClient)(cfg.url, cfg.token) if cfg else None
    for new_id in ids:
        try:
            if on and cms is not None:
                out.backlinks += _backlink(sessions, ctx, cms, new_id, english)
        except Exception as e:
            out.errors.append(f"backlinks: article {new_id}: {type(e).__name__}: {str(e)[:200]}")
        with tenant_session(sessions, ctx) as s:
            _mark(s, ctx, new_id, backlinks_at=func.now())
    return out


def _backlink(sessions, ctx, cms, new_id, english: bool) -> int:
    count = 0
    with tenant_session(sessions, ctx) as s:
        target = next((t for t in targets(s, ctx.tenant_id) if t.article_id == new_id), None)
        older = [t.article_id for t in targets(s, ctx.tenant_id, exclude=new_id)]
    if target is None:
        return 0
    for old_id in older:
        if count >= BACKLINKS_PER_ARTICLE:
            break
        with tenant_session(sessions, ctx) as s:
            old = s.get(Article, old_id)
            if old.status != "published" or s.scalar(
                select(func.count()).select_from(ArticleLink).where(ArticleLink.from_article == old_id)
            ) >= int(settings.get(s, "links.max_internal")):
                continue
            rev = s.get(ArticleRevision, old.current_revision_id)
            body, added = add_links(rev.body_html, [target], 1, english)
            if not added:
                continue
            new_rev = workflow.add_link_revision(s, old_id, body, allowed=own_link(s, ctx.tenant_id))
            s.add(ArticleLink(tenant_id=ctx.tenant_id, from_article=old_id, to_article=new_id, anchor=added[0][1],
                              kind="backlink", revision_id=new_rev.id))  # fmt: skip
            pub = s.get(ArticlePublication, old_id)
            # The CMS is updated inside the same transaction: if Directus refuses, nothing changes here either.
            cms.update(ARTICLES, pub.external_id, {"content": body})
            pub.sent_revision_id = new_rev.id
            audit.record(s, "article.backlink", target_type="article", target_id=str(old_id),
                         details={"to": str(new_id), "anchor": added[0][1]})  # fmt: skip
            count += 1
    return count
