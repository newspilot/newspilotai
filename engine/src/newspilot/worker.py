# SPDX-License-Identifier: AGPL-3.0-only
"""The worker: runs every site's pipeline on a schedule. One command, no extra services.

    newspilot worker run          # every minute, for every active site, do whatever is due

On each pass, for each site:
1. **Claim the site** with a lease (tenant_schedule). Two workers never work on the same site at once, and a lease
   left by a crashed worker runs out after LEASE_MINUTES.
2. **Scout** if schedule.scout_minutes have passed since the last scout.
3. **Score** new story ideas: right after a scout, and otherwise at most every SCORE_RETRY_MINUTES (so a model
   outage is not hammered every minute).
   Then **post** the shortlisted ideas to the site's Slack channel, if it uses Slack, for an editor to decide.
4. **Research** approved ideas, urgent ones first. "Waiting for more coverage" is tried again after
   COVERAGE_RETRY_HOURS.
5. **Draft** ideas whose research is ready. A failure is tried again after FAILURE_RETRY_HOURS. A site that is out of
   credits (hosted service) is asked again later, and that never counts as a try.
6. **Quality-check** new drafts. If the review could not run, it is tried again after FAILURE_RETRY_HOURS; the gate
   holds the article after three tries.
7. **Images**: a licensed photo, else a labelled AI illustration, for each checked article; and the backfill, which
   looks again for a real photo (newspilot.images).
   Between drafting and the check, **links** to the site's own published articles are added (newspilot.linking);
   after publishing, older articles get **backlinks** to new ones.
8. **Publish** to the site's Directus: a checked article becomes a draft there for an editor (or is published in
   auto mode), and what editors did in Directus is picked up (newspilot.directus). Before scouting, the site's
   categories and authors are read from Directus every directus.CMS_SYNC_MINUTES.

Research and drafting share one counter per idea: after MAX_TRIES tries in all, the idea expires with a note. The
retry times and the limit are the ones the earlier bots used.

Every step is wrapped, so one failing step or site never stops the rest. Each step does its own network calls
outside database transactions, as the step modules require.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from newspilot import (
    audit,
    directus,
    drafting,
    gate,
    images,
    indexnow,
    linking,
    newsletter,
    research,
    scoring,
    scout,
    settings,
    slack,
)
from newspilot.db.models import Article, ArticleCheck, Lead, TenantSchedule
from newspilot.tenancy import TenantContext, active_tenant_ids, tenant_session

LOG = logging.getLogger("newspilot.worker")

LEASE_MINUTES = 30
COVERAGE_RETRY_HOURS = 4
FAILURE_RETRY_HOURS = 1
MAX_TRIES = 3
TICK_SECONDS = 60
SCORE_RETRY_MINUTES = 15
PER_STEP_LIMIT = 10  # leads or articles handled per step per pass, so one site cannot starve the others
ACTOR = "system:worker"


@dataclass
class Deps:
    """What the worker calls out to. Defaults are the real clients; tests pass fakes."""

    llm: Any = None
    fetcher: Any = None
    search: Any = None
    slack: Any = None  # a function that makes a Slack client from a token (slack.SlackClient by default)
    secrets: Any = None  # a SecretStore (by default one using NEWSPILOT_MASTER_KEY)
    cms: Any = None  # a function that makes a Directus client from (url, token) (directus.DirectusClient by default)
    image_sources: Any = None  # where image searches go (image_search.Sources.default() by default)
    mailer: Any = None  # sends email (newsletter.SmtpMailer by default)

    def resolved(self) -> Deps:
        from newspilot.fetch import Fetcher
        from newspilot.llm.client import LLMClient
        from newspilot.search import ExaSearch

        return Deps(
            self.llm or LLMClient(),
            self.fetcher or Fetcher(),
            self.search or ExaSearch(),
            self.slack,
            self.secrets,
            self.cms,
            self.image_sources,
            self.mailer,
        )


@dataclass
class SiteRun:
    tenant_id: uuid.UUID
    claimed: bool = True
    done: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def count(self, step: str, n: int = 1) -> None:
        self.done[step] = self.done.get(step, 0) + n


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


# ── leases ──────────────────────────────────────────────────────────────────────────────────────────────────────


def claim(sessions: sessionmaker[Session], ctx: TenantContext, who: str) -> bool:
    with tenant_session(sessions, ctx) as s:
        s.execute(insert(TenantSchedule).values(tenant_id=ctx.tenant_id).on_conflict_do_nothing())
        taken = s.execute(
            update(TenantSchedule)
            .where(
                TenantSchedule.tenant_id == ctx.tenant_id,
                or_(
                    TenantSchedule.lease_until.is_(None),
                    TenantSchedule.lease_until < func.now(),
                    TenantSchedule.locked_by == who,
                ),
            )
            .values(locked_by=who, lease_until=func.now() + dt.timedelta(minutes=LEASE_MINUTES))
        ).rowcount
    return bool(taken)


def release(sessions: sessionmaker[Session], ctx: TenantContext, who: str, note: str) -> None:
    with tenant_session(sessions, ctx) as s:
        s.execute(
            update(TenantSchedule)
            .where(TenantSchedule.tenant_id == ctx.tenant_id, TenantSchedule.locked_by == who)
            .values(locked_by=None, lease_until=None, last_run_at=func.now(), last_run_note=note[:1000])
        )


# ── retry bookkeeping ───────────────────────────────────────────────────────────────────────────────────────────


def _retry_or_expire(sessions, ctx, lead_id: uuid.UUID, hours: int, why: str) -> str:
    """Count a try. Schedule the next one, or expire the lead after MAX_TRIES tries."""
    with tenant_session(sessions, ctx) as s:
        lead = s.scalars(select(Lead).where(Lead.id == lead_id).with_for_update()).one()
        lead.attempts += 1
        if lead.attempts >= MAX_TRIES:
            lead.status, lead.next_attempt_at = "expired", None
            lead.draft_note = f"expired after {lead.attempts} tries: {why}"[:1000]
            audit.record(
                s,
                "lead.expired",
                target_type="lead",
                target_id=str(lead_id),
                details={"tries": lead.attempts, "why": why[:300]},
            )
            return "expired"
        lead.next_attempt_at = func.now() + dt.timedelta(hours=hours)
        lead.updated_at = func.now()
        return "retry"


def _due(column):
    return or_(column.is_(None), column <= func.now())


# ── steps ───────────────────────────────────────────────────────────────────────────────────────────────────────


def _cms_sync(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    """Read the site's categories and authors from Directus, every directus.CMS_SYNC_MINUTES."""
    with tenant_session(sessions, ctx) as s:
        cfg = directus.config(s, deps.secrets)
        if cfg is None or not directus.sync_due(s):
            return
    result = directus.sync(sessions, ctx, (deps.cms or directus.DirectusClient)(cfg.url, cfg.token))
    run.count("cms_synced")
    run.errors.extend(result.errors)


def _images(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    result = images.run(sessions, ctx, llm=deps.llm, sources=deps.image_sources, cms_factory=deps.cms,
                        store=deps.secrets)  # fmt: skip
    for name in ("photos", "illustrations", "none", "replaced", "kept_editor"):
        n = getattr(result, name)
        if n:
            run.count(f"images_{name}", n)
    run.errors.extend(result.errors)


def _links(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    result = linking.forward(sessions, ctx)
    if result.forward:
        run.count("links_added", result.forward)


def _backlinks(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    result = linking.backlinks(sessions, ctx, cms_factory=deps.cms, store=deps.secrets)
    if result.backlinks:
        run.count("backlinks_added", result.backlinks)
    run.errors.extend(result.errors)


def _indexnow(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    sent = indexnow.run(sessions, ctx)
    if sent:
        run.count("indexnow_urls", sent)


def _newsletter(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    result = newsletter.run(sessions, ctx, mailer=deps.mailer, client_factory=deps.cms, store=deps.secrets)
    if result.confirmations:
        run.count("newsletter_confirmations", result.confirmations)
    if result.sent:
        run.count("newsletter_sent", result.sent)
    run.errors.extend(result.errors)


def _publish(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    result = directus.run(sessions, ctx, client_factory=deps.cms, store=deps.secrets, slack_factory=deps.slack)
    for name in ("drafts", "published", "approved_in_cms", "edited_in_cms", "taken_down", "put_back", "waiting"):
        n = getattr(result, name)
        if n:
            run.count(f"cms_{name}", n)
    run.errors.extend(result.errors)


def _scout_if_due(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    with tenant_session(sessions, ctx) as s:
        minutes = settings.get(s, "schedule.scout_minutes")
        last = s.scalar(select(TenantSchedule.last_scout_at).where(TenantSchedule.tenant_id == ctx.tenant_id))
        now = s.scalar(select(func.now()))
        if last is not None and now - last < dt.timedelta(minutes=minutes):
            return
    results = scout.run_all(sessions, ctx, deps.fetcher)
    run.count("scouted_sources", len(results))
    run.count("new_leads", sum(r.new_leads for r in results))
    with tenant_session(sessions, ctx) as s:
        s.execute(
            update(TenantSchedule).where(TenantSchedule.tenant_id == ctx.tenant_id).values(last_scout_at=func.now())
        )


def _score(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    with tenant_session(sessions, ctx) as s:
        if not s.scalar(select(func.count()).select_from(Lead).where(Lead.status == "new")):
            return
        last = s.scalar(select(TenantSchedule.last_score_at).where(TenantSchedule.tenant_id == ctx.tenant_id))
        now = s.scalar(select(func.now()))
        just_scouted = run.done.get("scouted_sources", 0) > 0
        if not just_scouted and last is not None and now - last < dt.timedelta(minutes=SCORE_RETRY_MINUTES):
            return
        s.execute(
            update(TenantSchedule).where(TenantSchedule.tenant_id == ctx.tenant_id).values(last_score_at=func.now())
        )
    result = scoring.run(sessions, ctx, deps.llm)
    run.count("scored", result.scored)
    run.count("shortlisted", result.shortlisted)
    run.errors.extend(f"scoring: {e}" for e in result.errors)


def _notify(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    result = slack.post_new_ideas(sessions, ctx, client_factory=deps.slack, store=deps.secrets)
    for name, n in (("slack_posted", result.posted), ("slack_cleared", result.cleared)):
        if n:
            run.count(name, n)
    run.errors.extend(result.errors)


def _research(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    with tenant_session(sessions, ctx) as s:
        ids = list(
            s.scalars(
                select(Lead.id)
                .where(
                    Lead.status == "approved",
                    or_(Lead.research_status.is_(None), Lead.research_status == "waiting"),
                    _due(Lead.next_attempt_at),
                )
                .order_by(Lead.urgent.desc(), Lead.approved_at)
                .limit(PER_STEP_LIMIT)
            )
        )
    for lead_id in ids:
        try:
            result = research.run_for_lead(sessions, ctx, lead_id, fetcher=deps.fetcher, search=deps.search)
        except Exception as e:
            run.errors.append(f"research {lead_id}: {type(e).__name__}: {str(e)[:200]}")
            _retry_or_expire(sessions, ctx, lead_id, FAILURE_RETRY_HOURS, f"research failed: {type(e).__name__}")
            continue
        run.count("researched")
        if result.status == "waiting":
            outcome = _retry_or_expire(sessions, ctx, lead_id, COVERAGE_RETRY_HOURS, result.note)
            run.count("research_expired" if outcome == "expired" else "research_waiting")


def _draft(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    with tenant_session(sessions, ctx) as s:
        ids = list(
            s.scalars(
                select(Lead.id)
                .where(Lead.status == "approved", Lead.research_status == "ready", _due(Lead.next_attempt_at))
                .order_by(Lead.urgent.desc(), Lead.approved_at)
                .limit(PER_STEP_LIMIT)
            )
        )
    for lead_id in ids:
        try:
            result = drafting.draft_lead(sessions, ctx, lead_id, deps.llm)
        except Exception as e:
            result = drafting.DraftResult(lead_id, "failed", notes=[f"{type(e).__name__}: {str(e)[:200]}"])
        if result.status == "refused":  # out of credits: ask again later, not a try
            with tenant_session(sessions, ctx) as s:
                s.execute(
                    update(Lead)
                    .where(Lead.id == lead_id)
                    .values(next_attempt_at=func.now() + dt.timedelta(hours=FAILURE_RETRY_HOURS))
                )
            run.count("draft_paused")
        elif result.status == "failed":
            run.errors.append(f"draft {lead_id}: {'; '.join(result.notes)}")
            outcome = _retry_or_expire(sessions, ctx, lead_id, FAILURE_RETRY_HOURS, "; ".join(result.notes))
            run.count("draft_expired" if outcome == "expired" else "draft_retry")
        else:
            run.count(f"draft_{result.status}")


def _check(sessions, ctx, deps: Deps, run: SiteRun) -> None:
    """New drafts, updates to published articles (newspilot.followups) whose new text is not checked yet, and those
    whose last check could not run, at most once per FAILURE_RETRY_HOURS."""
    with tenant_session(sessions, ctx) as s:
        latest = (
            select(ArticleCheck.outcome, ArticleCheck.checked_at, ArticleCheck.revision_id)
            .where(ArticleCheck.article_id == Article.id)
            .order_by(ArticleCheck.checked_at.desc())
            .limit(1)
            .lateral()
        )
        unchecked_update = and_(
            Article.status == "in_review",
            or_(latest.c.revision_id.is_(None), latest.c.revision_id != Article.current_revision_id),
        )
        rows = s.execute(
            select(Article.id, latest.c.outcome, latest.c.checked_at, latest.c.revision_id, Article.current_revision_id)
            .outerjoin(latest, true())
            .where(or_(Article.status == "draft", unchecked_update))
            .order_by(Article.created_at)
            .limit(PER_STEP_LIMIT)
        ).all()
        now = s.scalar(select(func.now()))
    for article_id, outcome, checked_at, checked_revision, current_revision in rows:
        same_text = checked_revision == current_revision
        if same_text and outcome == "unavailable" and now - checked_at < dt.timedelta(hours=FAILURE_RETRY_HOURS):
            continue
        if same_text and outcome in ("passed", "held"):
            continue  # already decided; a person moves it on from here
        try:
            result = gate.check_article(sessions, ctx, article_id, deps.llm)
            run.count(f"check_{result.outcome}")
        except Exception as e:
            run.errors.append(f"check {article_id}: {type(e).__name__}: {str(e)[:200]}")


STEPS: list[tuple[str, Callable]] = [
    ("cms", _cms_sync),
    ("scout", _scout_if_due),
    ("score", _score),
    ("notify", _notify),
    ("research", _research),
    ("draft", _draft),
    ("links", _links),
    ("check", _check),
    ("images", _images),
    ("publish", _publish),
    ("backlinks", _backlinks),
    ("indexnow", _indexnow),
    ("newsletter", _newsletter),
]


def run_site(sessions: sessionmaker[Session], tenant_id: uuid.UUID, deps: Deps, *, who: str | None = None) -> SiteRun:
    """One pass for one site: claim it, run every due step, give it back."""
    who = who or worker_id()
    ctx = TenantContext(tenant_id, actor=ACTOR)
    run = SiteRun(tenant_id)
    if not claim(sessions, ctx, who):
        run.claimed = False
        return run
    try:
        for name, step in STEPS:
            try:
                step(sessions, ctx, deps, run)
            except Exception as e:
                LOG.exception("site %s: step %s failed", tenant_id, name)
                run.errors.append(f"{name}: {type(e).__name__}: {str(e)[:200]}")
    finally:
        summary = ", ".join(f"{k} {v}" for k, v in sorted(run.done.items())) or "nothing to do"
        release(sessions, ctx, who, summary + (f"; {len(run.errors)} error(s)" if run.errors else ""))
    return run


def run_once(sessions: sessionmaker[Session], deps: Deps | None = None) -> list[SiteRun]:
    """One pass over every active site."""
    deps = (deps or Deps()).resolved()
    runs = []
    for tenant_id in active_tenant_ids(sessions):
        try:
            runs.append(run_site(sessions, tenant_id, deps))
        except Exception:  # never let one site stop the pass
            LOG.exception("site %s failed", tenant_id)
    return runs


def run_forever(
    sessions: sessionmaker[Session],
    deps: Deps | None = None,
    *,
    tick_seconds: int = TICK_SECONDS,
    stop: threading.Event | None = None,
) -> None:
    """Pass after pass until stop is set (the CLI sets it on Ctrl+C or SIGTERM)."""
    stop = stop or threading.Event()
    deps = (deps or Deps()).resolved()
    while not stop.is_set():
        for r in run_once(sessions, deps):
            if r.claimed and (r.done or r.errors):
                LOG.info(
                    "site %s: %s%s",
                    r.tenant_id,
                    ", ".join(f"{k} {v}" for k, v in sorted(r.done.items())),
                    f"; errors: {' | '.join(r.errors)}" if r.errors else "",
                )
        stop.wait(tick_seconds)
