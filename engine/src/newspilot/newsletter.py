# SPDX-License-Identifier: AGPL-3.0-only
"""The newsletter: a daily or weekly email digest of the site's newly published articles.

- **Signing up** happens on the website. A reader's address is "pending" until they click the link in the
  confirmation email (double opt-in), so nobody is sent a newsletter they did not ask for. Links carry a signed
  token (HMAC with a per-site key kept in the encrypted secret store), so no token is stored.
- **Every email** has a one-click unsubscribe link and the List-Unsubscribe headers (RFC 8058). Unsubscribed
  addresses are kept only so they are never emailed again; an admin can delete them.
- **What goes out:** what readers can see on the website: articles Directus has published since the last
  newsletter, newest first. Each was approved already (by an editor, or by the site's auto mode, in which case it
  carries the same "not reviewed by an editor" label as on the website). A period with no new articles is skipped.
  An admin can preview the next newsletter, and skip it.
- **When:** at the chosen time in the site's time zone, daily or on the chosen weekday. Each period is sent once
  (newsletter_issues), and newsletter_deliveries lets an interrupted send carry on without sending anyone a second
  copy.
- **Sending** goes through the site's own SMTP server, encrypted (STARTTLS or SSL), and only to a public address.
  For a test mail server on the operator's own machine (such as Mailpit), NEWSPILOT_ALLOW_PRIVATE_SMTP=1 allows a
  private address and "no encryption". Email is sent outside database transactions.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import smtplib
import socket
import ssl
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit, settings, timezones
from newspilot.db.models import (
    NewsletterDelivery,
    NewsletterIssue,
    NewsletterSubscriber,
    Tenant,
    TenantSecret,
)
from newspilot.secret_store import LocalKeyProvider, SecretStore, SecretValue
from newspilot.tenancy import TenantContext, current_context, tenant_session

SMTP_KEY_NAME = "smtp.password"  # the name of the secret, not its value
SIGNING_NAME = "newsletter.signing"
ALLOW_PRIVATE_ENV = "NEWSPILOT_ALLOW_PRIVATE_SMTP"
CONFIRM_DAYS = 7
RESEND_MINUTES = 10
CONFIRMS_PER_PASS = 100
SENDS_PER_PASS = 500
MAX_ARTICLES = 50
GIVE_UP_HOURS = 24
TIMEOUT_SECONDS = 30
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
AUTO_LABEL = "Published after automated checks; not reviewed by an editor."
# What the website's newsletter pages say, by step (also used when Directus is down and the full page cannot be shown).
PAGES = {
    "form": (
        "Get the newsletter",
        "New articles in your inbox. We send a confirmation email first, and every "
        "newsletter has a one-click unsubscribe.",
    ),
    "check": (
        "Check your inbox",
        "If the address can receive email, a confirmation link is on its way. Click it to "
        "start getting the newsletter.",
    ),
    "busy": ("Please try again later", "Too many sign-ups from your network. Please try again in a few minutes."),
    "error": ("Something went wrong", "Please go back and try again."),
    "confirm_ask": ("Confirm your subscription", "Click the button to start getting the newsletter."),
    "confirm_done": ("You are subscribed", "Thank you. The next newsletter will come to your inbox."),
    "unsubscribe_ask": ("Unsubscribe", "Click the button to stop getting the newsletter."),
    "unsubscribe_done": (
        "You are unsubscribed",
        "You will not get the newsletter any more. You can sign up again at any time.",
    ),
    "invalid": (
        "This link does not work",
        f"It may have expired or been cut short. Confirmation links work for "
        f"{CONFIRM_DAYS} days; you can sign up again.",
    ),
}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

env = Environment(loader=PackageLoader("newspilot.website", "templates"), autoescape=select_autoescape(["html"]))


class NewsletterError(RuntimeError):
    """The newsletter cannot be sent; the message says why, for the admin."""


def _store(store: SecretStore | None) -> SecretStore:
    return store or SecretStore(LocalKeyProvider.from_env())


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def normalize_email(value: str) -> str:
    email = (value or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise ValueError("Enter a valid email address.")
    return email


# ── the email connection ───────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    security: str
    username: str | None
    password: SecretValue | None
    from_address: str
    from_name: str


def smtp_config(session: Session, store: SecretStore | None = None) -> SmtpConfig | None:
    """The site's email connection, or None if it has not set one up."""
    host, sender = settings.get(session, "smtp.host"), settings.get(session, "smtp.from_address")
    if not host or not sender:
        return None
    tenant_id = current_context(session).tenant_id
    security = settings.get(session, "smtp.security") or "starttls"
    has_password = session.get(TenantSecret, (tenant_id, SMTP_KEY_NAME)) is not None
    return SmtpConfig(
        host=host, port=settings.get(session, "smtp.port") or {"ssl": 465, "plain": 1025}.get(security, 587),
        security=security,
        username=settings.get(session, "smtp.username") or None,
        password=_store(store).get(session, SMTP_KEY_NAME) if has_password else None,
        from_address=sender, from_name=_one_line(session.get(Tenant, tenant_id).name),
    )  # fmt: skip


Send = Callable[[EmailMessage], None]


class SmtpMailer:
    """Sends through the site's SMTP server: encrypted, and to public addresses only."""

    def __init__(self, resolver: Callable[[str, int], list[str]] | None = None) -> None:
        self._resolve = resolver or (lambda h, p: sorted({i[4][0] for i in socket.getaddrinfo(h, p)}))

    def _check(self, cfg: SmtpConfig) -> None:
        if os.environ.get(ALLOW_PRIVATE_ENV) == "1":
            return
        try:
            addresses = self._resolve(cfg.host, cfg.port)
        except OSError as e:
            raise NewsletterError(f"cannot find the email server {cfg.host}: {e}") from e
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if not ip.is_global:
                raise NewsletterError(f"the email server {cfg.host} is not a public address "
                                      f"(an operator can allow it with {ALLOW_PRIVATE_ENV}=1)")  # fmt: skip

    @contextlib.contextmanager
    def connect(self, cfg: SmtpConfig) -> Iterator[Send]:
        if cfg.security == "plain" and os.environ.get(ALLOW_PRIVATE_ENV) != "1":
            raise NewsletterError(f"email without encryption is only for a local test server: the operator must set "
                                  f"{ALLOW_PRIVATE_ENV}=1")  # fmt: skip
        self._check(cfg)
        tls = ssl.create_default_context()
        try:
            if cfg.security == "plain":  # a local test server (allowed above): no encryption, no sign-in
                smtp: smtplib.SMTP = smtplib.SMTP(cfg.host, cfg.port, timeout=TIMEOUT_SECONDS)
            elif cfg.security == "ssl":
                smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=TIMEOUT_SECONDS, context=tls)
            else:
                smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=TIMEOUT_SECONDS)
                smtp.ehlo()
                smtp.starttls(context=tls)  # never sends without encryption: this raises if the server cannot
                smtp.ehlo()
            if cfg.username and cfg.security != "plain":
                smtp.login(cfg.username, cfg.password.reveal() if cfg.password else "")
        except (OSError, smtplib.SMTPException) as e:
            raise NewsletterError(f"cannot connect to the email server {cfg.host}: {e}") from e
        try:
            yield smtp.send_message
        finally:
            with contextlib.suppress(OSError, smtplib.SMTPException):
                smtp.quit()


def message(cfg: SmtpConfig, to: str, subject: str, text: str, html: str | None = None, *,
            unsubscribe: str | None = None) -> EmailMessage:  # fmt: skip
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.from_name, cfg.from_address))
    msg["To"] = to
    msg["Subject"] = _one_line(subject)[:200]
    msg["Date"] = format_datetime(dt.datetime.now(dt.UTC))
    msg["Message-ID"] = make_msgid(domain=cfg.from_address.rsplit("@", 1)[-1])
    if unsubscribe:
        msg["List-Unsubscribe"] = f"<{unsubscribe}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


# ── signed links ───────────────────────────────────────────────────────────────────────────────────────────────


def _key(session: Session, store: SecretStore | None) -> bytes:
    store = _store(store)
    value = store.get(session, SIGNING_NAME)
    if value is None:
        store.put(session, SIGNING_NAME, secrets.token_urlsafe(32))
        value = store.get(session, SIGNING_NAME)
    return value.reveal().encode()


def _sign(key: bytes, kind: str, sid: uuid.UUID, issued: int) -> str:
    return hmac.new(key, f"{kind}:{sid}:{issued}".encode(), hashlib.sha256).hexdigest()[:32]


def make_token(key: bytes, kind: str, sid: uuid.UUID, issued: int = 0) -> str:
    return f"{sid.hex}.{issued}.{_sign(key, kind, sid, issued)}"


def read_token(key: bytes, kind: str, token: str, *, max_age: dt.timedelta | None = None) -> uuid.UUID | None:
    try:
        sid_hex, issued_text, sig = (token or "").split(".")
        sid, issued = uuid.UUID(hex=sid_hex), int(issued_text)
    except ValueError:
        return None
    if not hmac.compare_digest(sig, _sign(key, kind, sid, issued)):
        return None
    if max_age is not None and dt.datetime.now(dt.UTC).timestamp() - issued > max_age.total_seconds():
        return None
    return sid


def links(session: Session, store: SecretStore | None, base: str, sid: uuid.UUID) -> dict[str, str]:
    key, now = _key(session, store), int(dt.datetime.now(dt.UTC).timestamp())
    return {"confirm": f"{base}/newsletter/confirm?t={make_token(key, 'confirm', sid, now)}",
            "unsubscribe": f"{base}/newsletter/unsubscribe?t={make_token(key, 'unsubscribe', sid)}"}  # fmt: skip


# ── readers ────────────────────────────────────────────────────────────────────────────────────────────────────


def subscribe(session: Session, email: str) -> None:
    """A reader signs up. The confirmation email is sent by the worker. Says nothing about whether the address was
    already on the list, so the form cannot be used to find out who subscribes."""
    email = normalize_email(email)
    row = session.scalar(select(NewsletterSubscriber).where(NewsletterSubscriber.email == email).with_for_update())
    now = dt.datetime.now(dt.UTC)
    if row is None:
        session.add(NewsletterSubscriber(tenant_id=current_context(session).tenant_id, email=email))
    elif row.status == "unsubscribed":
        row.status, row.unsubscribed_at, row.confirm_sent_at, row.updated_at = "pending", None, None, func.now()
    elif (
        row.status == "pending"
        and row.confirm_sent_at
        and now - row.confirm_sent_at > dt.timedelta(minutes=RESEND_MINUTES)
    ):
        row.confirm_sent_at, row.updated_at = None, func.now()  # send the confirmation again
    session.flush()


def confirm(session: Session, store: SecretStore | None, token: str) -> bool:
    sid = read_token(_key(session, store), "confirm", token, max_age=dt.timedelta(days=CONFIRM_DAYS))
    row = session.get(NewsletterSubscriber, sid) if sid else None
    if row is None or row.status == "unsubscribed":
        return False
    if row.status == "pending":
        row.status, row.confirmed_at, row.updated_at = "confirmed", func.now(), func.now()
        audit.record(session, "newsletter.confirmed", target_type="subscriber", target_id=str(row.id))
    return True


def unsubscribe(session: Session, store: SecretStore | None, token: str) -> bool:
    sid = read_token(_key(session, store), "unsubscribe", token)
    row = session.get(NewsletterSubscriber, sid) if sid else None
    if row is None:
        return False
    if row.status != "unsubscribed":
        row.status, row.unsubscribed_at, row.updated_at = "unsubscribed", func.now(), func.now()
        audit.record(session, "newsletter.unsubscribed", target_type="subscriber", target_id=str(row.id))
    return True


def remove(session: Session, subscriber_id: uuid.UUID) -> None:
    """An admin deletes an address for good (for example on the person's request)."""
    session.execute(NewsletterDelivery.__table__.delete().where(NewsletterDelivery.subscriber_id == subscriber_id))
    session.execute(NewsletterSubscriber.__table__.delete().where(NewsletterSubscriber.id == subscriber_id))
    audit.record(session, "newsletter.subscriber_removed", target_type="subscriber", target_id=str(subscriber_id))


def counts(session: Session) -> dict[str, int]:
    rows = session.execute(select(NewsletterSubscriber.status, func.count()).group_by(NewsletterSubscriber.status))
    return {"pending": 0, "confirmed": 0, "unsubscribed": 0, **dict(rows.all())}


# ── the schedule ───────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Plan:
    frequency: str
    day: str
    hour: int
    zone: Any

    @classmethod
    def of(cls, session: Session) -> Plan:
        time_ = settings.get(session, "newsletter.time") or "08:00"
        return cls(settings.get(session, "newsletter.frequency") or "weekly",
                   settings.get(session, "newsletter.day") or "monday", int(time_[:2]),
                   timezones.site_zone(session))  # fmt: skip

    def period(self, local: dt.datetime) -> str:
        if self.frequency == "daily":
            return local.date().isoformat()
        year, week, _ = local.isocalendar()
        return f"{year}-W{week:02d}"

    def length(self) -> dt.timedelta:
        return dt.timedelta(days=1 if self.frequency == "daily" else 7)

    def slots(self, now: dt.datetime) -> Iterator[tuple[str, dt.datetime]]:
        """Send times from today on, as (period, time)."""
        today = now.astimezone(self.zone).date()
        for n in range(15):
            day = today + dt.timedelta(days=n)
            if self.frequency == "weekly" and DAYS[day.weekday()] != self.day:
                continue
            at = dt.datetime(day.year, day.month, day.day, self.hour, tzinfo=self.zone)
            yield self.period(at), at

    def due(self, now: dt.datetime) -> tuple[str, dt.datetime] | None:
        """Today's period if its time has passed (on the right weekday, for a weekly newsletter)."""
        first = next(self.slots(now), None)
        if first and first[1].date() == now.astimezone(self.zone).date() and first[1] <= now:
            return first
        return None


def _issue(session: Session, period: str) -> NewsletterIssue | None:
    return session.scalar(select(NewsletterIssue).where(NewsletterIssue.period == period))


def next_send(session: Session, now: dt.datetime | None = None) -> tuple[str, dt.datetime] | None:
    """The next newsletter that would go out: its period and time (now or later)."""
    now = now or dt.datetime.now(dt.UTC)
    for period, at in Plan.of(session).slots(now):
        if _issue(session, period) is None and (at > now or at.date() == now.astimezone(at.tzinfo).date()):
            return period, at
    return None


def skip(session: Session, period: str, at: dt.datetime) -> NewsletterIssue:
    """An admin skips the next newsletter. Its articles are not sent later either."""
    if _issue(session, period) is not None:
        raise ValueError("That newsletter has already gone out or been skipped.")
    issue = NewsletterIssue(tenant_id=current_context(session).tenant_id, period=period, status="skipped",
                            note="skipped by an editor", decided_by=current_context(session).actor,
                            finished_at=at)  # fmt: skip
    session.add(issue)
    session.flush()
    audit.record(session, "newsletter.skipped", target_type="newsletter", target_id=period)
    return issue


def _since(session: Session, plan: Plan, now: dt.datetime) -> dt.datetime:
    last = session.scalar(
        select(func.max(func.coalesce(NewsletterIssue.finished_at, NewsletterIssue.created_at)))
        .where(NewsletterIssue.status.in_(("sent", "skipped", "sending")))
    )  # fmt: skip
    return max(last, now - plan.length()) if last else now - plan.length()


# ── what goes out ──────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Site:
    name: str
    base: str
    publisher: str
    contact: str
    accent: str
    on_accent: str = "#ffffff"


def _site(session: Session) -> Site | None:
    tenant = session.get(Tenant, current_context(session).tenant_id)
    if not tenant.domain:
        return None
    from newspilot.website.app import text_on

    accent = settings.get(session, "website.accent") or "#1a56db"
    return Site(_one_line(tenant.name), f"https://{tenant.domain}", tenant.publisher_name or tenant.name,
                tenant.publisher_contact or "", accent, text_on(accent))  # fmt: skip


def articles(content, site: Site, since: dt.datetime, now: dt.datetime, limit: int | None) -> list[dict[str, Any]]:
    """Articles the website shows that were published since the last newsletter, newest first."""
    wanted = min(limit or MAX_ARTICLES, MAX_ARTICLES)
    rows = [s for s in content.latest(limit=MAX_ARTICLES) if s.published_at and since < s.published_at <= now]
    return [{"title": _one_line(s.title), "url": f"{site.base}{s.path}", "standfirst": _one_line(s.standfirst),
             "section": s.section.name if s.section else "", "label": "" if s.reviewed_by_person else AUTO_LABEL}
            for s in rows[:wanted]]  # fmt: skip


def _content(session: Session, client_factory, store):
    from newspilot import directus
    from newspilot.website.content import DirectusContent

    cfg = directus.config(session, store)
    if cfg is None:
        raise NewsletterError("the site has no Directus yet")
    return DirectusContent((client_factory or directus.DirectusClient)(cfg.url, cfg.token), cms_url=cfg.url)


def subject_for(site: Site, items: list[dict[str, Any]], local: dt.datetime) -> str:
    return _one_line(f"{site.name}: {items[0]['title']}" + (f" and {len(items) - 1} more" if len(items) > 1 else ""))


def render_issue(site: Site, items: list[dict[str, Any]], local: dt.datetime, unsubscribe: str) -> tuple[str, str]:
    ctx = {"site": site, "items": items, "date": f"{local.day} {local:%B %Y}", "unsubscribe": unsubscribe}
    return env.get_template("email/digest.txt").render(**ctx), env.get_template("email/digest.html").render(**ctx)


@dataclass
class Preview:
    period: str | None = None
    at: dt.datetime | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    problem: str | None = None


def preview(sessions, ctx: TenantContext, *, client_factory=None, store=None, now=None) -> Preview:
    """The next newsletter as it would be if it went out now (for the admin panel)."""
    now = now or dt.datetime.now(dt.UTC)
    with tenant_session(sessions, ctx) as s:
        nxt, site, plan = next_send(s, now), _site(s), Plan.of(s)
        limit = settings.get(s, "newsletter.max_articles")
        if site is None:
            return Preview(*(nxt or (None, None)), problem="Set your website's domain first (Connections).")
        if smtp_config(s, store) is None:
            return Preview(*(nxt or (None, None)), problem="Set up the email connection first (Connections).")
        since = _since(s, plan, now)
        try:
            content = _content(s, client_factory, store)
        except Exception as e:  # no Directus, or it cannot be reached: the page still opens, and says why
            return Preview(*(nxt or (None, None)), problem=f"Cannot read articles from Directus: {e}.")
    try:
        items = articles(content, site, since, now, limit)
    except Exception as e:  # Directus unavailable: the page still opens
        return Preview(*(nxt or (None, None)), problem=f"Cannot read articles from Directus ({type(e).__name__}).")
    return Preview(*(nxt or (None, None)), items=items)


# ── the worker step ────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class RunResult:
    confirmations: int = 0
    sent: int = 0
    issues: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _start_issue(sessions, ctx, *, client_factory, store, now, result: RunResult) -> None:
    """Start today's newsletter if it is due: with its articles, or skipped if there are none."""
    with tenant_session(sessions, ctx) as s:
        if not settings.get(s, "newsletter.enabled"):
            return
        plan = Plan.of(s)
        due = plan.due(now)
        if due is None or _issue(s, due[0]) is not None:
            return
        site = _site(s)
        if site is None:
            return
        since, limit = _since(s, plan, now), settings.get(s, "newsletter.max_articles")
        content = _content(s, client_factory, store)
    items = articles(content, site, since, now, limit)  # a network call: outside the transaction
    period, at = due
    with tenant_session(sessions, ctx) as s:
        if _issue(s, period) is not None:  # another worker got there first
            return
        local = now.astimezone(at.tzinfo)
        issue = NewsletterIssue(tenant_id=ctx.tenant_id, period=period, articles=items,
                                status="sending" if items else "skipped",
                                subject=subject_for(site, items, local) if items else None,
                                note=None if items else "no new articles",
                                finished_at=None if items else now)  # fmt: skip
        s.add(issue)
        s.flush()
        audit.record(s, "newsletter.started" if items else "newsletter.skipped", target_type="newsletter",
                     target_id=period, details={"articles": len(items)})  # fmt: skip
    result.issues.append(f"{period}: {'sending' if items else 'no new articles'}")


def run(sessions: sessionmaker[Session], ctx: TenantContext, *, mailer=None, client_factory=None,
        store: SecretStore | None = None, now: dt.datetime | None = None) -> RunResult:  # fmt: skip
    """One pass: send confirmation emails, start a due newsletter, and send it (carrying on from an earlier pass)."""
    now, result = now or dt.datetime.now(dt.UTC), RunResult()
    with tenant_session(sessions, ctx) as s:
        cfg, site = smtp_config(s, store), _site(s)
        if cfg is None or site is None:
            return result
    try:
        _start_issue(sessions, ctx, client_factory=client_factory, store=store, now=now, result=result)
    except Exception as e:
        result.errors.append(f"newsletter: {type(e).__name__}: {str(e)[:200]}")

    with tenant_session(sessions, ctx) as s:
        pending = list(s.scalars(
            select(NewsletterSubscriber.id).where(NewsletterSubscriber.status == "pending",
                                                  NewsletterSubscriber.confirm_sent_at.is_(None))
            .order_by(NewsletterSubscriber.created_at).limit(CONFIRMS_PER_PASS)))  # fmt: skip
        issue = s.scalar(select(NewsletterIssue).where(NewsletterIssue.status == "sending")
                         .order_by(NewsletterIssue.created_at))  # fmt: skip
        issue_id = issue.id if issue else None
        if issue is not None and now - issue.created_at > dt.timedelta(hours=GIVE_UP_HOURS):
            issue.status, issue.finished_at = "failed", func.now()
            issue.note = f"stopped after {GIVE_UP_HOURS} hours: {issue.note or 'not all sent'}"[:1000]
            issue_id = None
    if not pending and issue_id is None:
        return result

    mailer = mailer or SmtpMailer()
    try:
        with mailer.connect(cfg) as send:
            for sid in pending:
                _confirm_one(sessions, ctx, cfg, site, store, sid, send)
                result.confirmations += 1
            if issue_id is not None:
                _send_issue(sessions, ctx, cfg, site, store, issue_id, send, now, result)
    except (NewsletterError, OSError, smtplib.SMTPException) as e:
        result.errors.append(f"newsletter: {type(e).__name__}: {str(e)[:200]}")
        if issue_id is not None:
            with tenant_session(sessions, ctx) as s:
                s.get(NewsletterIssue, issue_id).note = f"last error: {str(e)[:300]}"
    return result


def _confirm_one(sessions, ctx, cfg, site: Site, store, sid: uuid.UUID, send: Send) -> None:
    with tenant_session(sessions, ctx) as s:
        row = s.get(NewsletterSubscriber, sid)
        to, link = row.email, links(s, store, site.base, sid)
    ctx_vars = {"site": site, "confirm": link["confirm"], "days": CONFIRM_DAYS}
    text = env.get_template("email/confirm.txt").render(**ctx_vars)
    html = env.get_template("email/confirm.html").render(**ctx_vars)
    with contextlib.suppress(smtplib.SMTPRecipientsRefused):  # an address that takes no mail is not tried again
        send(message(cfg, to, f"Confirm your subscription to {site.name}", text, html))
    with tenant_session(sessions, ctx) as s:
        s.get(NewsletterSubscriber, sid).confirm_sent_at = func.now()


def _send_issue(sessions, ctx, cfg, site: Site, store, issue_id: uuid.UUID, send: Send, now, result: RunResult) -> None:
    with tenant_session(sessions, ctx) as s:
        issue = s.get(NewsletterIssue, issue_id)
        items, subject = list(issue.articles), issue.subject or site.name
        local = (issue.created_at or now).astimezone(timezones.site_zone(s))
        done = select(NewsletterDelivery.subscriber_id).where(NewsletterDelivery.issue_id == issue_id)
        readers = s.execute(
            select(NewsletterSubscriber.id, NewsletterSubscriber.email)
            .where(NewsletterSubscriber.status == "confirmed", NewsletterSubscriber.id.not_in(done))
            .order_by(NewsletterSubscriber.confirmed_at).limit(SENDS_PER_PASS)
        ).all()  # fmt: skip
        unsub = {sid: links(s, store, site.base, sid)["unsubscribe"] for sid, _ in readers}
    for sid, email in readers:
        text, html = render_issue(site, items, local, unsub[sid])
        delivered = True
        try:
            send(message(cfg, email, subject, text, html, unsubscribe=unsub[sid]))
        except smtplib.SMTPRecipientsRefused:
            delivered = False  # this address refuses mail: recorded, so it is not tried again for this issue
        with tenant_session(sessions, ctx) as s:
            s.add(NewsletterDelivery(issue_id=issue_id, subscriber_id=sid, tenant_id=ctx.tenant_id))
            if delivered:
                s.get(NewsletterIssue, issue_id).sent_count += 1
        result.sent += delivered
    if len(readers) < SENDS_PER_PASS:
        with tenant_session(sessions, ctx) as s:
            issue = s.get(NewsletterIssue, issue_id)
            issue.status, issue.finished_at, issue.note = "sent", func.now(), None
            audit.record(s, "newsletter.sent", target_type="newsletter", target_id=issue.period,
                         details={"sent": issue.sent_count, "articles": len(items)})  # fmt: skip


def send_test(sessions, ctx: TenantContext, to: str, *, mailer=None, store=None) -> None:
    """A test email to check the connection (from the admin panel)."""
    with tenant_session(sessions, ctx) as s:
        cfg = smtp_config(s, store)
        name = _one_line(s.get(Tenant, ctx.tenant_id).name)
    if cfg is None:
        raise NewsletterError("Set the email server and the address to send from first.")
    text = f"This is a test email from {name}'s NewsPilot AI admin panel. The email connection works."
    with (mailer or SmtpMailer()).connect(cfg) as send:
        send(message(cfg, normalize_email(to), f"{name}: test email", text))
