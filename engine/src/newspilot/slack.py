# SPDX-License-Identifier: AGPL-3.0-only
"""Slack approvals. Shortlisted story ideas are posted to the site's channel with the site's own categories in a
menu, and Approve, Urgent and Reject buttons. Anyone in the channel can decide. After a decision the message is
deleted and only the person who clicked sees a confirmation.

Setup for each site (docs/slack.md has the steps and a ready-made Slack app manifest):
- the secrets slack.bot_token (the app's "xoxb-" token) and slack.signing_secret;
- the setting slack.channel (the channel's ID);
- in the Slack app, the interactivity address <web address>/slack/<site>/interactions, served by `newspilot serve`.

Safety:
- Every click is checked against the site's signing secret, and must be less than five minutes old. A site with no
  signing secret accepts no clicks at all.
- Only clicks in the site's own channel count.
- The person is recorded as user:slack:<workspace>:<user>, and every decision goes to the audit log.
- Text from sources is escaped, so a headline cannot mention @channel or hide a link.
- Replies go only to Slack's own reply addresses (https://hooks.slack.com/...).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit, categories, leads, settings
from newspilot.db.models import Category, Lead, LeadNotice, Tenant, TenantSecret
from newspilot.secret_store import LocalKeyProvider, SecretStore, SecretValue
from newspilot.tenancy import TenantContext, current_context, tenant_session

LOG = logging.getLogger("newspilot.slack")

API = "https://slack.com/api/"
REPLY_HOST = "hooks.slack.com"
BOT_KEY_NAME = "slack.bot_token"
SIGNING_KEY_NAME = "slack.signing_secret"
CHANNEL_SETTING = "slack.channel"
MAX_CLICK_AGE_SECONDS = 300  # Slack's own advice: refuse older requests, so a recorded click cannot be replayed
POST_LIMIT = 20  # story ideas posted per site per pass of the worker
MAX_MENU_OPTIONS = 100  # Slack's limit for a menu
# Slack errors that mean the token itself is no good: stop using it until it is replaced.
AUTH_ERRORS = frozenset({"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"})
HINTS = {
    "channel_not_found": "Slack cannot find the channel in slack.channel: check the channel ID",
    "not_in_channel": "the Slack app is not in the channel: invite it there (type /invite and choose the app)",
    "is_archived": "the channel in slack.channel is archived",
}
_SLACK_ID = re.compile(r"^[A-Z0-9]{2,32}$")
DECISIONS = ("approve", "urgent", "reject")


class SlackError(RuntimeError):
    """Slack answered with an error code (for example invalid_auth or channel_not_found)."""

    def __init__(self, code: str) -> None:
        super().__init__(HINTS.get(code, f"Slack said {code}"))
        self.code = code


# ── checking clicks ─────────────────────────────────────────────────────────────────────────────────────────────


def verify_signature(
    secret: SecretValue | None, timestamp: str, signature: str, body: bytes, *, now: float | None = None
) -> bool:
    """True if Slack sent this request: the signature matches the site's signing secret and it is recent."""
    if secret is None or not timestamp or not signature:
        return False
    try:
        age = abs((time.time() if now is None else now) - int(timestamp))
    except ValueError:
        return False
    if age > MAX_CLICK_AGE_SECONDS:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.reveal().encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# ── talking to Slack ────────────────────────────────────────────────────────────────────────────────────────────


class SlackClient:
    """The few Slack calls the engine makes, with the site's bot token."""

    def __init__(self, token: SecretValue, http: httpx.Client | None = None) -> None:
        self._token = token
        self._http = http or httpx.Client(timeout=10)

    def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(2):
            r = self._http.post(API + method, json=payload, headers={"Authorization": f"Bearer {self._token.reveal()}"})
            if r.status_code == 429 and attempt == 0:  # rate limited: wait as asked, once
                time.sleep(min(float(r.headers.get("Retry-After", "1") or 1), 5))
                continue
            r.raise_for_status()
            data = r.json()
            if not data.get("ok"):
                raise SlackError(str(data.get("error") or "unknown_error"))
            return data
        raise SlackError("ratelimited")

    def check(self) -> dict[str, Any]:
        return self._call("auth.test", {})

    def post_message(self, channel: str, text: str, blocks: list[dict] | None = None) -> str:
        payload: dict[str, Any] = {"channel": channel, "text": text, "unfurl_links": False, "unfurl_media": False}
        if blocks:
            payload["blocks"] = blocks
        return str(self._call("chat.postMessage", payload)["ts"])

    def delete_message(self, channel: str, ts: str) -> None:
        self._call("chat.delete", {"channel": channel, "ts": ts})

    def reply(self, response_url: str, text: str) -> None:
        """A message only the person who clicked can see. Sent only to Slack's own reply address."""
        if not is_reply_url(response_url):
            raise ValueError("not a Slack reply address")
        self._http.post(response_url, json={"text": text, "response_type": "ephemeral", "replace_original": False})


ClientFactory = Callable[[SecretValue | None], Any]


def is_reply_url(url: str) -> bool:
    parts = urlsplit(url or "")
    return parts.scheme == "https" and parts.hostname == REPLY_HOST and parts.port is None


# ── a site's Slack setup ────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SlackConfig:
    channel: str
    token: SecretValue


class SlackNotReady(RuntimeError):
    """Slack is set up for the site but cannot be used: the token was rejected."""


def _store(store: SecretStore | None) -> SecretStore:
    return store or SecretStore(LocalKeyProvider.from_env())


def config(session: Session, store: SecretStore | None = None) -> SlackConfig | None:
    """The site's Slack setup, or None if the site does not use Slack (no channel or no token)."""
    ctx = current_context(session)
    channel = settings.get(session, CHANNEL_SETTING)
    row = session.get(TenantSecret, (ctx.tenant_id, BOT_KEY_NAME))
    if not channel or row is None:
        return None
    if row.status == "invalid":
        raise SlackNotReady(f"Slack rejected the site's {BOT_KEY_NAME} ({row.check_message}); replace it to continue")
    token = _store(store).get(session, BOT_KEY_NAME)
    return SlackConfig(channel, token) if token is not None else None


def signing_secret(sessions: sessionmaker[Session], tenant_id: uuid.UUID, store: SecretStore | None = None):
    """The site's signing secret, or None if the site is not active or has none (then no click is accepted)."""
    with tenant_session(sessions, TenantContext(tenant_id, actor="system:web")) as s:
        tenant = s.get(Tenant, tenant_id)
        if tenant is None or tenant.status != "active":
            return None
        if s.get(TenantSecret, (tenant_id, SIGNING_KEY_NAME)) is None:
            return None
        return _store(store).get(s, SIGNING_KEY_NAME)


# ── the message for a story idea ────────────────────────────────────────────────────────────────────────────────


def escape(text: str) -> str:
    """Slack's escaping: with &, < and > escaped, text cannot form links or mentions such as <!channel>."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _link(url: str, label: str) -> str:
    if urlsplit(url or "").scheme not in ("http", "https") or any(c.isspace() for c in url):
        return escape(label)
    return f"<{escape(url).replace('|', '%7C')}|{escape(label).replace('|', '/')}>"


def _clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def idea_message(lead: Lead, cats: list[Category]) -> tuple[str, list[dict[str, Any]]]:
    """The fallback text and the blocks for one story idea."""
    title = _clip(lead.title, 250)
    lines = [f"*{escape(title)}*"]
    meta = [_link(lead.source_url, lead.outlet or urlsplit(lead.source_url).hostname or "source")]
    if lead.score is not None:
        meta.append(f"score {lead.score:g}")
    lines.append(" · ".join(meta))
    if lead.score_reason:
        lines.append(f"_{escape(_clip(lead.score_reason, 300))}_")
    if lead.summary:
        lines.append(escape(_clip(lead.summary, 500)))
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}]

    options = [{"text": {"type": "plain_text", "text": _clip(c.name, 75)}, "value": str(c.id)} for c in cats][
        :MAX_MENU_OPTIONS
    ]
    if options:
        menu: dict[str, Any] = {
            "type": "static_select",
            "action_id": "category",
            "placeholder": {"type": "plain_text", "text": "Choose a category"},
            "options": options,
        }
        initial = next((o for o in options if o["value"] == str(lead.suggested_category_id)), None)
        if initial:
            menu["initial_option"] = initial
        blocks.append({"type": "actions", "block_id": "category", "elements": [menu]})

    value = str(lead.id)
    blocks.append(
        {
            "type": "actions",
            "block_id": "decision",
            "elements": [
                {"type": "button", "action_id": "approve", "style": "primary", "value": value,
                 "text": {"type": "plain_text", "text": "Approve"}},
                {"type": "button", "action_id": "urgent", "value": value,
                 "text": {"type": "plain_text", "text": "Urgent"}},
                {"type": "button", "action_id": "reject", "style": "danger", "value": value,
                 "text": {"type": "plain_text", "text": "Reject"}},
            ],
        }
    )  # fmt: skip
    return title, blocks


# ── posting new ideas (a step of the worker) ────────────────────────────────────────────────────────────────────


@dataclass
class PostResult:
    configured: bool = True
    posted: int = 0
    cleared: int = 0
    errors: list[str] = field(default_factory=list)


def _default_factory(token: SecretValue | None) -> SlackClient:
    return SlackClient(token)  # type: ignore[arg-type]


def post_new_ideas(
    sessions: sessionmaker[Session],
    ctx: TenantContext,
    *,
    client_factory: ClientFactory | None = None,
    store: SecretStore | None = None,
    limit: int = POST_LIMIT,
) -> PostResult:
    """Post shortlisted ideas that are not in Slack yet, best first. Remove messages for ideas decided elsewhere
    (for example on the command line). Slack is called outside database transactions."""
    with tenant_session(sessions, ctx) as s:
        cfg = config(s, store)
        if cfg is None:
            return PostResult(configured=False)
        posted = select(LeadNotice.lead_id).where(LeadNotice.via == "slack")
        new = list(
            s.scalars(
                select(Lead)
                .where(Lead.status == "shortlisted", Lead.id.not_in(posted))
                .order_by(Lead.score.desc().nulls_last(), Lead.created_at, Lead.id)
                .limit(limit)
            )
        )
        cats = categories.all_active(s)
        messages = [(lead.id, *idea_message(lead, cats)) for lead in new] if _batch_due(s) else []
        stale = s.execute(
            select(LeadNotice.id, LeadNotice.channel, LeadNotice.message_ref)
            .join(Lead, Lead.id == LeadNotice.lead_id)
            .where(LeadNotice.via == "slack", LeadNotice.cleared_at.is_(None), Lead.status != "shortlisted")
            .limit(limit)
        ).all()

    out = PostResult()
    client = (client_factory or _default_factory)(cfg.token)
    for lead_id, text, blocks in messages:
        try:
            ts = client.post_message(cfg.channel, text, blocks)
        except SlackError as e:
            _failed(sessions, ctx, e, store, out)
            break  # the same error would repeat for every idea
        except httpx.HTTPError as e:
            out.errors.append(f"slack: {type(e).__name__}")
            break
        with tenant_session(sessions, ctx) as s:
            s.execute(
                insert(LeadNotice)
                .values(tenant_id=ctx.tenant_id, lead_id=lead_id, via="slack", channel=cfg.channel, message_ref=ts)
                .on_conflict_do_nothing()
            )
        out.posted += 1

    for notice_id, channel, ts in stale:
        try:
            client.delete_message(channel, ts)
        except SlackError as e:
            if e.code != "message_not_found":
                out.errors.append(f"slack: {e}")
                continue
        except httpx.HTTPError as e:
            out.errors.append(f"slack: {type(e).__name__}")
            continue
        _cleared(sessions, ctx, notice_id)
        out.cleared += 1
    return out


def _batch_due(s: Session) -> bool:
    """With slack.post_every_minutes set, ideas go out together, at most once in that many minutes."""
    every = settings.get(s, "slack.post_every_minutes")
    if not every:
        return True
    last = s.scalar(select(func.max(LeadNotice.posted_at)).where(LeadNotice.via == "slack"))
    return last is None or s.scalar(select(func.now())) - last >= dt.timedelta(minutes=int(every))


def _failed(sessions, ctx, e: SlackError, store: SecretStore | None, out: PostResult) -> None:
    out.errors.append(f"slack: {e}")
    if e.code in AUTH_ERRORS:  # stop using the token until it is replaced
        with tenant_session(sessions, ctx) as s:
            SecretStore(None).mark_checked(s, BOT_KEY_NAME, ok=False, message=f"Slack said {e.code}")


def _cleared(sessions, ctx, notice_id) -> None:
    with tenant_session(sessions, ctx) as s:
        s.execute(update(LeadNotice).where(LeadNotice.id == notice_id).values(cleared_at=func.now()))


# ── handling a click ────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class Outcome:
    """What to send back once the click is handled: a private reply, and the message to delete."""

    reply: str | None = None
    response_url: str | None = None
    delete: tuple[str, str] | None = None
    token: SecretValue | None = None


def _who(actor: str | None) -> str:
    """How to show who decided: a Slack mention for Slack users, else the recorded name."""
    if not actor:
        return "someone"
    parts = actor.split(":")
    if parts[:2] == ["user", "slack"] and len(parts) == 4:
        return f"<@{parts[3]}>"
    return escape(actor.split(":", 1)[-1])


def _selected_category(payload: dict[str, Any]) -> str | None:
    values = ((payload.get("state") or {}).get("values") or {}).get("category") or {}
    option = (values.get("category") or {}).get("selected_option") or {}
    return option.get("value") or None


def handle_interaction(
    sessions: sessionmaker[Session], tenant_id: uuid.UUID, payload: dict[str, Any], store: SecretStore | None = None
) -> Outcome:
    """A verified click from Slack. Only the database work happens here; the reply and the deletion are sent
    afterwards (see follow_up), so Slack gets its answer within its three seconds."""
    actions = payload.get("actions") or []
    if payload.get("type") != "block_actions" or not actions:
        return Outcome()
    action = actions[0]
    decision = action.get("action_id")
    if decision not in DECISIONS:
        return Outcome()  # for example choosing a category: read when a button is clicked
    out = Outcome(response_url=payload.get("response_url"))
    user = payload.get("user") or {}
    user_id = str(user.get("id") or "")
    team_id = str((payload.get("team") or {}).get("id") or user.get("team_id") or "")
    channel = str((payload.get("channel") or {}).get("id") or "")
    ts = str((payload.get("container") or {}).get("message_ts") or (payload.get("message") or {}).get("ts") or "")
    try:
        lead_id = uuid.UUID(str(action.get("value") or ""))
    except ValueError:
        out.reply = "That button is not valid."
        return out
    if not (_SLACK_ID.match(user_id) and _SLACK_ID.match(team_id)):
        out.reply = "Slack did not say who clicked, so nothing was changed."
        return out

    ctx = TenantContext(tenant_id, actor=f"user:slack:{team_id}:{user_id}")
    with tenant_session(sessions, ctx) as s:
        if channel != settings.get(s, CHANNEL_SETTING):
            out.reply = "Decisions on story ideas count only in the site's own Slack channel."
            return out
        try:
            cfg = config(s, store)
        except Exception:  # an unusable token: the decision still counts, the message just stays
            LOG.warning("site %s: Slack token unusable; the message will not be deleted", tenant_id)
            cfg = None
        out.token = cfg.token if cfg else None
        out.delete = (channel, ts) if ts else None

        cat_name = None
        cat_id = None
        if decision in ("approve", "urgent") and categories.all_active(s):
            chosen = _selected_category(payload)
            if not chosen:
                out.reply, out.delete = f"Choose a category first, then click {decision.title()}.", None
                return out
            try:
                cat = categories.get(s, uuid.UUID(chosen))
            except ValueError:
                cat = None
            if cat is None or not cat.active:
                out.reply, out.delete = "That category is no longer available. Choose another one.", None
                return out
            cat_id, cat_name = cat.id, cat.name

        try:
            if decision == "reject":
                lead = leads.reject(s, lead_id)
            else:
                lead = leads.approve(s, lead_id, cat_id, urgent=decision == "urgent")
        except LookupError:
            out.reply = "This story idea no longer exists."
            _clear_notice(s, lead_id)
            return out
        except ValueError:
            lead = s.get(Lead, lead_id)
            done_by = f" by {_who(lead.approved_by)}" if lead.approved_by else ""
            out.reply = f"Already {lead.status}{done_by}: *{escape(_clip(lead.title, 150))}*"
            _clear_notice(s, lead_id)
            return out
        audit.record(
            s,
            "lead.decided_in_slack",
            target_type="lead",
            target_id=str(lead_id),
            details={"decision": decision, "slack_user": str(user.get("username") or user.get("name") or "")[:80]},
        )
        _clear_notice(s, lead_id)
        title = f"*{escape(_clip(lead.title, 150))}*" + (f" · {escape(cat_name)}" if cat_name else "")
        out.reply = {
            "approve": f"Approved: {title}",
            "urgent": f"Approved as urgent: {title}. It will be researched and drafted first.",
            "reject": f"Rejected: {title}",
        }[decision]
    return out


def _clear_notice(session: Session, lead_id: uuid.UUID) -> None:
    session.execute(
        update(LeadNotice)
        .where(LeadNotice.lead_id == lead_id, LeadNotice.via == "slack", LeadNotice.cleared_at.is_(None))
        .values(cleared_at=func.now())
    )


def follow_up(outcome: Outcome, client_factory: ClientFactory | None = None) -> None:
    """Send the private reply and delete the decided message. Never raises: the decision is already saved."""
    client = (client_factory or _default_factory)(outcome.token)
    if outcome.reply and outcome.response_url and is_reply_url(outcome.response_url):
        try:
            client.reply(outcome.response_url, outcome.reply)
        except Exception as e:
            LOG.warning("Slack reply failed: %s", type(e).__name__)
    if outcome.delete and outcome.token is not None:
        try:
            client.delete_message(*outcome.delete)
        except Exception as e:
            LOG.warning("Slack message not deleted: %s", e)


def notify(sessions: sessionmaker[Session], ctx: TenantContext, text: str, *, client_factory=None, store=None) -> bool:
    """A plain message to the site's channel (for example "article ready for review"). Never raises; False if the
    site does not use Slack or the message could not be sent."""
    try:
        with tenant_session(sessions, ctx) as s:
            cfg = config(s, store)
        if cfg is None:
            return False
        (client_factory or _default_factory)(cfg.token).post_message(cfg.channel, text)
        return True
    except Exception as e:
        LOG.warning("Slack message not sent: %s", e)
        return False


def send_test_message(sessions: sessionmaker[Session], ctx: TenantContext, *, client_factory=None, store=None) -> str:
    """Check the token and the channel by posting a short message. Returns the Slack workspace's name."""
    with tenant_session(sessions, ctx) as s:
        cfg = config(s, store)
        if cfg is None:
            raise SlackNotReady(f"set the secret {BOT_KEY_NAME} and the setting {CHANNEL_SETTING} first")
        has_signing = s.get(TenantSecret, (ctx.tenant_id, SIGNING_KEY_NAME)) is not None
    client = (client_factory or _default_factory)(cfg.token)
    info = client.check()
    client.post_message(cfg.channel, "NewsPilot AI is connected. Story ideas for approval will appear here.")
    with tenant_session(sessions, ctx) as s:
        SecretStore(None).mark_checked(s, BOT_KEY_NAME, ok=True)
    if not has_signing:
        raise SlackNotReady(f"posting works, but buttons will not until the secret {SIGNING_KEY_NAME} is set")
    return str(info.get("team") or "")
