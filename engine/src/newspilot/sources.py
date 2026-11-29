# SPDX-License-Identifier: AGPL-3.0-only
"""Sources: the feeds a site watches for story ideas, and outlet rules (allow, block, link-only) per domain."""

from __future__ import annotations

import re
import uuid
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from newspilot import audit
from newspilot.db.models import OUTLET_RULES, OutletRule, Source
from newspilot.fetch import host_of
from newspilot.tenancy import current_context

_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


# ── sources ─────────────────────────────────────────────────────────────────────────────────────────────────────


def add(session: Session, url: str, name: str | None = None) -> Source:
    """Add a feed (or return it if the site already has it)."""
    ctx = current_context(session)
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"a source must be an http(s) address, got {url!r}")
    existing = session.scalars(select(Source).where(Source.url == url)).first()
    if existing:
        return existing
    src = Source(tenant_id=ctx.tenant_id, url=url, name=name)
    session.add(src)
    session.flush()
    audit.record(session, "source.added", target_type="source", target_id=str(src.id), details={"url": url})
    return src


def get(session: Session, source_id: uuid.UUID) -> Source | None:
    current_context(session)
    return session.scalars(select(Source).where(Source.id == source_id)).first()


def all_sources(session: Session, *, enabled_only: bool = False) -> list[Source]:
    current_context(session)
    stmt = select(Source).order_by(Source.created_at)
    if enabled_only:
        stmt = stmt.where(Source.enabled.is_(True))
    return list(session.scalars(stmt))


def set_enabled(session: Session, source_id: uuid.UUID, enabled: bool) -> Source:
    src = get(session, source_id)
    if src is None:
        raise LookupError(f"source {source_id} not found")
    src.enabled, src.updated_at = enabled, func.now()
    if enabled:
        src.consecutive_failures = 0
    session.flush()
    audit.record(
        session, "source.enabled" if enabled else "source.disabled", target_type="source", target_id=str(src.id)
    )
    return src


def remove(session: Session, source_id: uuid.UUID) -> bool:
    """Delete a source. Its leads stay; they just no longer point at it."""
    src = get(session, source_id)
    if src is None:
        return False
    session.delete(src)
    session.flush()
    audit.record(session, "source.removed", target_type="source", target_id=str(source_id), details={"url": src.url})
    return True


# ── outlet rules ────────────────────────────────────────────────────────────────────────────────────────────────


def normalize_domain(value: str) -> str:
    domain = value.strip().lower()
    if "://" in domain:
        domain = host_of(domain)
    domain = domain.rstrip(".")
    if domain.startswith("www."):
        domain = domain[4:]
    if not _DOMAIN.match(domain):
        raise ValueError(f"not a domain: {value!r}")
    return domain


def set_rule(session: Session, domain: str, rule: str, note: str | None = None) -> OutletRule:
    if rule not in OUTLET_RULES:
        raise ValueError(f"rule must be one of {OUTLET_RULES}")
    ctx = current_context(session)
    domain = normalize_domain(domain)
    row = session.get(OutletRule, (ctx.tenant_id, domain))
    if row is None:
        row = OutletRule(tenant_id=ctx.tenant_id, domain=domain, rule=rule, note=note, updated_by=ctx.actor)
        session.add(row)
    else:
        row.rule, row.note, row.updated_by, row.updated_at = rule, note, ctx.actor, func.now()
    session.flush()
    audit.record(session, "outlet.rule", target_type="outlet", target_id=domain, details={"rule": rule})
    return row


def set_press_images(session: Session, domain: str, allowed: bool) -> OutletRule:
    """The site owner allows (or stops) using this outlet's own images: for example a company's or a public body's
    newsroom whose images are meant for the press. Recorded as the owner's decision; not a machine-checked licence."""
    ctx = current_context(session)
    domain = normalize_domain(domain)
    row = session.get(OutletRule, (ctx.tenant_id, domain))
    if row is None:
        row = OutletRule(tenant_id=ctx.tenant_id, domain=domain, rule="allow", updated_by=ctx.actor)
        session.add(row)
    if allowed and row.rule in ("block", "link_only"):
        raise ValueError(f"{domain} is {row.rule}: its pages are not used, so its images cannot be either")
    row.press_images, row.updated_by, row.updated_at = allowed, ctx.actor, func.now()
    session.flush()
    audit.record(session, "outlet.press_images", target_type="outlet", target_id=domain, details={"allowed": allowed})
    return row


def remove_rule(session: Session, domain: str) -> bool:
    ctx = current_context(session)
    row = session.get(OutletRule, (ctx.tenant_id, normalize_domain(domain)))
    if row is None:
        return False
    session.delete(row)
    session.flush()
    audit.record(session, "outlet.rule_removed", target_type="outlet", target_id=row.domain)
    return True


def all_rules(session: Session) -> list[OutletRule]:
    current_context(session)
    return list(session.scalars(select(OutletRule).order_by(OutletRule.domain)))


def rule_for(rules: dict[str, str], url_or_host: str) -> str | None:
    """The most specific rule for a host: news.example.com is covered by a rule for example.com."""
    host = host_of(url_or_host) if "://" in url_or_host else url_or_host.lower().removeprefix("www.")
    labels = host.split(".")
    for i in range(len(labels) - 1):
        rule = rules.get(".".join(labels[i:]))
        if rule:
            return rule
    return None


def rules_map(session: Session) -> dict[str, str]:
    return {r.domain: r.rule for r in all_rules(session)}
