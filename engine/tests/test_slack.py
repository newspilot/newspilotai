# SPDX-License-Identifier: AGPL-3.0-only
"""Slack approvals: posting story ideas, and the Approve, Urgent and Reject buttons, through the real web app."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import time
import uuid
from urllib.parse import urlencode

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from newspilot import categories, leads, settings, slack, worker
from newspilot.db import AuditEntry, Lead, LeadNotice, Tenant, TenantSecret
from newspilot.secret_store import SecretStore, SecretValue
from newspilot.tenancy import tenant_session
from newspilot.web import create_app

CHANNEL = "C0TESTCHAN1"
SIGNING_VALUE = "test-signing-value"
BOT = "xoxb-test-bot"
REPLY_URL = "https://hooks.slack.com/actions/T1/1/abc"


class FakeSlack:
    """Stands in for Slack. Used as the client factory: calling it with a token returns itself."""

    def __init__(self, fail: str | None = None) -> None:
        self.fail, self.posts, self.deleted, self.replies, self.tokens = fail, [], [], [], []

    def __call__(self, token):
        self.tokens.append(token)
        return self

    def check(self):
        return {"team": "Newsroom"}

    def post_message(self, channel, text, blocks=None):
        if self.fail:
            raise slack.SlackError(self.fail)
        self.posts.append((channel, text, blocks))
        return f"1700000000.{len(self.posts):06d}"

    def delete_message(self, channel, ts):
        self.deleted.append((channel, ts))

    def reply(self, url, text):
        assert slack.is_reply_url(url)
        self.replies.append(text)


# ── signatures and message text (no database) ───────────────────────────────────────────────────────────────


def _sign(body: bytes, ts: str, value: str = SIGNING_VALUE) -> str:
    return "v0=" + hmac.new(value.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()


def test_signature_must_match_and_be_recent():
    body, now = b"payload=%7B%7D", time.time()
    ts = str(int(now))
    secret = SecretValue(SIGNING_VALUE)
    assert slack.verify_signature(secret, ts, _sign(body, ts), body, now=now)
    assert not slack.verify_signature(secret, ts, _sign(body, ts, "another-value"), body, now=now)
    assert not slack.verify_signature(secret, ts, _sign(body, ts), body + b"x", now=now)
    assert not slack.verify_signature(secret, ts, _sign(body, ts), body, now=now + 301)  # a replayed click
    assert not slack.verify_signature(None, ts, _sign(body, ts), body, now=now)  # no secret: nothing accepted
    assert not slack.verify_signature(secret, "soon", _sign(body, "soon"), body, now=now)


def test_replies_go_only_to_slack():
    assert slack.is_reply_url(REPLY_URL)
    for url in (
        "http://hooks.slack.com/x",
        "https://hooks.slack.com.evil.example/x",
        "https://169.254.169.254/",
        "https://hooks.slack.com:8443/x",
        "",
    ):
        assert not slack.is_reply_url(url)  # fmt: skip


def test_text_from_sources_cannot_mention_or_hide_links():
    lead = Lead(
        id=uuid.uuid4(), title="Big news <!channel> & <https://evil.example|click>", source_url="https://n.example/a|b",
        outlet="N", summary="<@U123> said", score=7.5, score_reason="it is *big*", suggested_category_id=None,
    )  # fmt: skip
    text, blocks = slack.idea_message(lead, [])
    shown = blocks[0]["text"]["text"]
    assert "<!channel>" not in shown and "<https://evil" not in shown and "<@U123>" not in shown
    assert "&lt;!channel&gt; &amp;" in shown and "<https://n.example/a%7Cb|N>" in shown
    assert [b["action_id"] for b in blocks[-1]["elements"]] == ["approve", "urgent", "reject"]
    assert len(blocks) == 2  # no categories: no menu


# ── a site using Slack ──────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def site(sessions, two_tenants, keys):
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    store = SecretStore(keys)
    with tenant_session(sessions, ctx) as s:
        settings.put(s, slack.CHANNEL_SETTING, CHANNEL)
        store.put(s, slack.BOT_KEY_NAME, BOT)
        store.put(s, slack.SIGNING_KEY_NAME, SIGNING_VALUE)
        slug = s.get(Tenant, ctx.tenant_id).slug
    return dataclasses.make_dataclass("Site", ["ctx", "slug", "store"])(ctx, slug, store)


def _idea(sessions, ctx, title="Council approves budget", score=8.0, status="shortlisted", suggested=None):
    with tenant_session(sessions, ctx) as s:
        lead, _ = leads.get_or_create(s, source_url=f"https://n.example/{uuid.uuid4().hex}", title=title, score=score)
        if status != "new":
            leads.set_status(s, lead.id, status)
        if suggested:
            lead.suggested_category_id = suggested
        return lead.id


def _lead(sessions, ctx, lead_id) -> Lead:
    with tenant_session(sessions, ctx) as s:
        return s.get(Lead, lead_id)


def _payload(lead_id, action="approve", category=None, channel=CHANNEL, user="U1", team="T1"):
    p = {
        "type": "block_actions",
        "user": {"id": user, "username": "priya", "team_id": team},
        "team": {"id": team},
        "channel": {"id": channel},
        "container": {"message_ts": "1700000000.000001"},
        "response_url": REPLY_URL,
        "actions": [{"action_id": action, "value": str(lead_id)}],
    }
    if category:
        p["state"] = {"values": {"category": {"category": {"selected_option": {"value": str(category)}}}}}
    return p


@pytest.fixture
def web(sessions, site):
    fake = FakeSlack()
    client = TestClient(create_app(sessions, client_factory=fake, store=site.store))

    def click(payload, *, slug=site.slug, value=SIGNING_VALUE, ts=None):
        body = urlencode({"payload": json.dumps(payload)}).encode()
        ts = str(int(time.time())) if ts is None else ts
        headers = {
            "content-type": "application/x-www-form-urlencoded",
            "x-slack-request-timestamp": ts,
            "x-slack-signature": _sign(body, ts, value),
        }
        return client.post(f"/slack/{slug}/interactions", content=body, headers=headers)

    click.fake = fake
    click.client = client
    return click


@pytest.mark.usefixtures("database")
def test_ideas_are_posted_once_best_first(sessions, site):
    low = _idea(sessions, site.ctx, "Smaller story", score=6.0)
    high = _idea(sessions, site.ctx, "Bigger story", score=9.0)
    _idea(sessions, site.ctx, "Not shortlisted", status="new")
    fake = FakeSlack()
    first = slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store)
    assert first.posted == 2 and [p[1] for p in fake.posts] == ["Bigger story", "Smaller story"]
    assert fake.tokens == [SecretValue(BOT)] and fake.posts[0][0] == CHANNEL
    assert slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store).posted == 0
    with tenant_session(sessions, site.ctx) as s:
        refs = {n.lead_id: n.message_ref for n in s.scalars(select(LeadNotice))}
    assert set(refs) == {low, high}


@pytest.mark.usefixtures("database")
def test_a_site_without_slack_is_left_alone(sessions, two_tenants):
    ctx = two_tenants[1]
    _idea(sessions, ctx)
    fake = FakeSlack()
    assert slack.post_new_ideas(sessions, ctx, client_factory=fake).configured is False and not fake.posts


@pytest.mark.usefixtures("database")
def test_slack_errors_are_explained_and_a_rejected_token_is_not_reused(sessions, site):
    _idea(sessions, site.ctx)
    _idea(sessions, site.ctx, "Another")
    out = slack.post_new_ideas(sessions, site.ctx, client_factory=FakeSlack("not_in_channel"), store=site.store)
    assert out.posted == 0 and len(out.errors) == 1 and "invite it" in out.errors[0]

    out = slack.post_new_ideas(sessions, site.ctx, client_factory=FakeSlack("invalid_auth"), store=site.store)
    with tenant_session(sessions, site.ctx) as s:
        assert s.get(TenantSecret, (site.ctx.tenant_id, slack.BOT_KEY_NAME)).status == "invalid"
    with pytest.raises(slack.SlackNotReady):
        slack.post_new_ideas(sessions, site.ctx, client_factory=FakeSlack(), store=site.store)


@pytest.mark.usefixtures("database")
def test_ideas_decided_elsewhere_are_removed_from_slack(sessions, site):
    lead_id = _idea(sessions, site.ctx)
    fake = FakeSlack()
    slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store)
    with tenant_session(sessions, dataclasses.replace(site.ctx, actor="cli:editor")) as s:
        leads.approve(s, lead_id)
    out = slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store)
    assert out.cleared == 1 and fake.deleted == [(CHANNEL, "1700000000.000001")]
    assert slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store).cleared == 0


@pytest.mark.usefixtures("database")
def test_approve_records_the_person_and_removes_the_message(sessions, site, web):
    with tenant_session(sessions, site.ctx) as s:
        cat = categories.upsert(s, slug="city", name="City")
    lead_id = _idea(sessions, site.ctx, suggested=cat.id)
    r = web(_payload(lead_id, category=cat.id))
    assert r.status_code == 200
    lead = _lead(sessions, site.ctx, lead_id)
    assert (lead.status, lead.approved_by, lead.category_id, lead.urgent) == (
        "approved",
        "user:slack:T1:U1",
        cat.id,
        False,
    )
    assert web.fake.deleted == [(CHANNEL, "1700000000.000001")] and web.fake.replies[-1].startswith("Approved: ")
    with tenant_session(sessions, site.ctx) as s:
        actions = [a.action for a in s.scalars(select(AuditEntry).where(AuditEntry.target_id == str(lead_id)))]
    assert "lead.approved" in actions and "lead.decided_in_slack" in actions

    web(_payload(lead_id, action="reject", user="U2"))  # a second editor, a moment later
    assert _lead(sessions, site.ctx, lead_id).status == "approved"
    assert web.fake.replies[-1].startswith("Already approved by <@U1>")


@pytest.mark.usefixtures("database")
def test_a_category_must_be_chosen_when_the_site_has_categories(sessions, site, web):
    with tenant_session(sessions, site.ctx) as s:
        categories.upsert(s, slug="city", name="City")
    lead_id = _idea(sessions, site.ctx)
    web(_payload(lead_id))
    assert _lead(sessions, site.ctx, lead_id).status == "shortlisted"
    assert web.fake.replies[-1].startswith("Choose a category first") and not web.fake.deleted


@pytest.mark.usefixtures("database")
def test_urgent_and_reject(sessions, site, web):
    urgent, rejected = _idea(sessions, site.ctx), _idea(sessions, site.ctx, "Dull")
    web(_payload(urgent, action="urgent"))
    web(_payload(rejected, action="reject"))
    assert _lead(sessions, site.ctx, urgent).urgent is True
    assert _lead(sessions, site.ctx, rejected).status == "rejected"


@pytest.mark.usefixtures("database")
def test_clicks_without_a_valid_signature_change_nothing(sessions, site, web, two_tenants):
    lead_id = _idea(sessions, site.ctx)
    assert web(_payload(lead_id), value="guessed-value").status_code == 401
    assert web(_payload(lead_id), ts=str(int(time.time()) - 600)).status_code == 401  # replayed
    assert web(_payload(lead_id), slug="no-such-site").status_code == 404
    with tenant_session(sessions, two_tenants[1]) as s:  # a site with no signing secret accepts no clicks
        other_slug = s.get(Tenant, two_tenants[1].tenant_id).slug
    assert web(_payload(lead_id), slug=other_slug).status_code == 401
    assert _lead(sessions, site.ctx, lead_id).status == "shortlisted" and not web.fake.replies


@pytest.mark.usefixtures("database")
def test_only_the_sites_channel_counts(sessions, site, web):
    lead_id = _idea(sessions, site.ctx)
    web(_payload(lead_id, channel="C0OTHERCHAN"))
    assert _lead(sessions, site.ctx, lead_id).status == "shortlisted" and "own Slack channel" in web.fake.replies[-1]


@pytest.mark.usefixtures("database")
def test_another_sites_ideas_and_categories_are_out_of_reach(sessions, site, web, two_tenants):
    other = dataclasses.replace(two_tenants[1], actor="system:setup")
    their_lead = _idea(sessions, other)
    with tenant_session(sessions, other) as s:
        their_cat = categories.upsert(s, slug="sport", name="Sport")
    web(_payload(their_lead))
    assert web.fake.replies[-1] == "This story idea no longer exists."
    assert _lead(sessions, other, their_lead).status == "shortlisted"

    with tenant_session(sessions, site.ctx) as s:
        categories.upsert(s, slug="city", name="City")
    mine = _idea(sessions, site.ctx)
    web(_payload(mine, category=their_cat.id))
    assert "no longer available" in web.fake.replies[-1] and _lead(sessions, site.ctx, mine).status == "shortlisted"


@pytest.mark.usefixtures("database")
def test_the_worker_posts_ideas_and_takes_urgent_ones_first(sessions, site, monkeypatch):
    fake = FakeSlack()
    worker._notify(
        sessions, site.ctx, worker.Deps(slack=fake, secrets=site.store), run := worker.SiteRun(site.ctx.tenant_id)
    )
    assert run.done == {} and not fake.posts
    first, second = _idea(sessions, site.ctx, "First"), _idea(sessions, site.ctx, "Second")
    worker._notify(sessions, site.ctx, worker.Deps(slack=fake, secrets=site.store), run)
    assert run.done == {"slack_posted": 2}

    with tenant_session(sessions, dataclasses.replace(site.ctx, actor="user:editor")) as s:
        leads.approve(s, first)
        leads.approve(s, second, urgent=True)
    seen = []
    monkeypatch.setattr(worker.research, "run_for_lead", lambda sessions, ctx, lead_id, **kw: seen.append(lead_id) or
                        type("R", (), {"status": "ready", "note": ""})())  # fmt: skip
    worker._research(sessions, site.ctx, worker.Deps(), worker.SiteRun(site.ctx.tenant_id))
    assert seen == [second, first]


def test_health_check(sessions):
    assert TestClient(create_app(sessions)).get("/healthz").text == "ok"


def test_a_person_decides_never_the_system(sessions):
    assert not slack._SLACK_ID.match("U1:evil") and slack._who("user:slack:T1:U9") == "<@U9>"
    with pytest.raises(PermissionError):
        leads.reject(
            type("S", (), {"info": {"tenant_context": worker.TenantContext(uuid.uuid4(), actor="system:worker")}})(),
            uuid.uuid4(),
        )
