# SPDX-License-Identifier: AGPL-3.0-only
"""Internal links, backlinks under the link-only exception, IndexNow, and Slack batches."""

from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import json
import uuid

import httpx
import pytest
import sqlalchemy.exc
from sqlalchemy import select, update

from newspilot import categories, directus, directus_schema, indexnow, leads, linking, settings, slack, workflow
from newspilot.db import Approval, Article, ArticleLink, ArticlePublication, ArticleRevision, LeadNotice, Tenant
from newspilot.secret_store import SecretStore
from newspilot.tenancy import TenantContext, tenant_session
from tests.test_directus import URL, FakeDirectus
from tests.test_slack import FakeSlack

ALL_TICKED = dict.fromkeys(workflow.REQUIRED_CHECKLIST, True)
_N = itertools.count()


def test_links_go_on_existing_words_in_paragraphs_only():
    targets = [linking.Target(uuid.uuid4(), "Riverside housing budget passes", "https://n.example/city/budget"),
               linking.Target(uuid.uuid4(), "Library opens on Sundays", "https://n.example/city/library")]  # fmt: skip
    body = ("<h2>Riverside housing budget</h2><p>The riverside housing budget was debated.</p>"
            '<p>Earlier, the <a href="https://x.example">library opens on Sundays</a> story.</p>'
            "<p>The library opens on Sundays from May.</p>")  # fmt: skip
    new, added = linking.add_links(body, targets, 5, english=True)
    assert "<h2>Riverside housing budget</h2>" in new  # never in a heading
    assert '<p>The <a href="https://n.example/city/budget">riverside housing budget</a> was debated.</p>' in new
    assert '<p>The <a href="https://n.example/city/library">library opens on Sundays</a> from May.</p>' in new
    assert workflow.text_without_links(new) == workflow.text_without_links(body)  # the words are unchanged
    assert len(linking.add_links(body, targets, 1, english=True)[1]) == 1  # the limit holds


# ── a site with published articles ──────────────────────────────────────────────────────────────────────────


@pytest.fixture
def site(sessions, two_tenants, keys):
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    store = SecretStore(keys)
    with tenant_session(sessions, ctx) as s:
        s.get(Tenant, ctx.tenant_id).domain = "links.example.org"
        settings.put(s, directus.URL_SETTING, URL)
        store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
        categories.upsert(s, slug="city", name="City")
    cms = FakeDirectus({c.name: {f.name for f in c.fields} for c in directus_schema.LAYOUT})
    yield dataclasses.make_dataclass("Site", ["ctx", "store", "cms"])(ctx, store, cms)
    with tenant_session(sessions, ctx) as s:
        s.get(Tenant, ctx.tenant_id).domain = None


def _published(sessions, site, title, body, *, auto=False):
    """A live article, approved by a person, sent to the (fake) Directus."""
    person = dataclasses.replace(site.ctx, actor="user:editor")
    with tenant_session(sessions, person) as s:
        cat = categories.by_slug(s, "city")
        lead, _ = leads.get_or_create(s, source_url=f"https://n.example/{next(_N)}", title=title)
        leads.approve(s, lead.id, cat.id)
        art = workflow.create_article(s, title=title, body_html=body, lead_id=lead.id)
        workflow.submit_for_review(s, art.id)
        rev = art.current_revision_id
        workflow.approve(s, art.id, rev, ALL_TICKED)
        workflow.mark_published(s, art.id)
        slug = directus.slugify(title, "x")
        item = site.cms.create(directus_schema.ARTICLES, {"slug": slug, "content": body, "status": "published"})
        s.add(ArticlePublication(article_id=art.id, tenant_id=site.ctx.tenant_id, target="directus",
                                 external_id=str(item["id"]), slug=slug, sent_revision_id=rev,
                                 remote_status="published"))  # fmt: skip
        return art.id, item["id"]


def _draft(sessions, site, body):
    with tenant_session(sessions, TenantContext(site.ctx.tenant_id, actor="system:pipeline")) as s:
        return workflow.create_article(s, title="New story", body_html=body).id


@pytest.mark.usefixtures("database")
def test_a_new_draft_links_to_published_articles(sessions, site):
    old, _ = _published(sessions, site, "Riverside housing budget passes", "<p>Old.</p>")
    draft = _draft(sessions, site, "<p>Yesterday the riverside housing budget passed after a vote.</p>")
    out = linking.forward(sessions, site.ctx)
    with tenant_session(sessions, site.ctx) as s:
        rev = s.get(ArticleRevision, s.get(Article, draft).current_revision_id)
        link = s.scalars(select(ArticleLink)).one()
    assert out.forward == 1 and rev.origin == "internal_links" and rev.number == 2
    assert 'href="https://links.example.org/city/riverside-housing-budget-passes"' in rev.body_html
    assert (link.from_article, link.to_article, link.kind) == (draft, old, "forward")
    assert linking.forward(sessions, site.ctx).forward == 0  # once per article


@pytest.mark.usefixtures("database")
def test_links_can_be_switched_off(sessions, site):
    _published(sessions, site, "Riverside housing budget passes", "<p>Old.</p>")
    with tenant_session(sessions, site.ctx) as s:
        settings.put(s, "links.internal", False)
    draft = _draft(sessions, site, "<p>The riverside housing budget passed.</p>")
    linking.forward(sessions, site.ctx)
    with tenant_session(sessions, site.ctx) as s:
        assert s.get(ArticleRevision, s.get(Article, draft).current_revision_id).number == 1


@pytest.mark.usefixtures("database")
def test_backlinks_keep_a_live_article_live_and_reviewed(sessions, site):
    old, old_item = _published(sessions, site, "Council meets", "<p>The new footbridge plan was discussed.</p>")
    new, _ = _published(sessions, site, "New footbridge plan approved", "<p>Approved today.</p>")
    out = linking.backlinks(sessions, site.ctx, cms_factory=site.cms, store=site.store)
    assert out.backlinks == 1 and not out.errors
    with tenant_session(sessions, site.ctx) as s:
        art = s.get(Article, old)
        rev = s.get(ArticleRevision, art.current_revision_id)
        decision = s.scalars(select(Approval).where(Approval.revision_id == rev.id)).one()
    assert art.status == "published" and art.published_revision_id == rev.id and art.disclosure == "human_reviewed"
    assert (decision.decision, decision.carries) == ("links_added", "approved")
    assert 'href="https://links.example.org/city/new-footbridge-plan-approved"' in rev.body_html
    assert site.cms.article(old_item)["content"] == rev.body_html  # Directus has the same text
    assert directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store).edited_in_cms == 0


@pytest.mark.usefixtures("database")
def test_the_link_only_exception_cannot_change_words(sessions, site):
    old, _ = _published(sessions, site, "Council meets", "<p>The footbridge plan was discussed.</p>")
    system = TenantContext(site.ctx.tenant_id, actor="system:links")
    own = lambda url: url.startswith("https://links.example.org/")  # noqa: E731
    with pytest.raises(workflow.WorkflowError), tenant_session(sessions, system) as s:
        workflow.add_link_revision(s, old, '<p>The <a href="https://links.example.org/a">bridge</a> was approved.</p>',
                                   allowed=own)  # fmt: skip
    with pytest.raises(workflow.WorkflowError), tenant_session(sessions, system) as s:
        workflow.add_link_revision(s, old, '<p>The <a href="https://elsewhere.example/">footbridge plan</a> was '
                                   "discussed.</p>", allowed=own)  # fmt: skip
    with (
        pytest.raises(workflow.WorkflowError),
        tenant_session(sessions, dataclasses.replace(site.ctx, actor="user:x")) as s,
    ):
        workflow.add_link_revision(s, old, '<p>The <a href="https://links.example.org/a">footbridge plan</a> was '
                                   "discussed.</p>", allowed=own)  # fmt: skip


@pytest.mark.usefixtures("database")
def test_the_database_refuses_a_links_added_decision_on_changed_words(sessions, site):
    old, _ = _published(sessions, site, "Council meets", "<p>The footbridge plan was discussed.</p>")
    with (
        pytest.raises(sqlalchemy.exc.DBAPIError, match="links_added refused"),
        tenant_session(sessions, TenantContext(site.ctx.tenant_id, actor="system:links")) as s,
    ):
        art = s.get(Article, old)
        prev = s.scalars(select(Approval).where(Approval.revision_id == art.current_revision_id)).one()
        rev = workflow._add_revision(s, art, title="Council meets", standfirst=None,
                                     body_html="<p>The plan was rejected.</p>", origin="internal_links")  # fmt: skip
        s.add(Approval(tenant_id=art.tenant_id, article_id=art.id, revision_id=rev.id, content_hash=rev.content_hash,
                       decision="links_added", approver="system:links", checklist={}, carried_from=prev.id,
                       carries="approved"))  # fmt: skip
        s.flush()


# ── IndexNow ────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_indexnow_is_told_about_changed_articles(sessions, site):
    sent = []
    http = httpx.Client(
        transport=httpx.MockTransport(lambda r: sent.append(json.loads(r.content)) or httpx.Response(200))
    )
    assert indexnow.run(sessions, site.ctx, http=http) == 0  # first run only starts the clock
    with tenant_session(sessions, site.ctx) as s:
        s.execute(
            update(indexnow.TenantSchedule).values(last_indexnow_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5))
        )
    _published(sessions, site, "Footbridge opens", "<p>Open.</p>")
    assert indexnow.run(sessions, site.ctx, http=http) == 1
    payload = sent[0]
    assert payload["urlList"] == ["https://links.example.org/city/footbridge-opens"]
    assert payload["keyLocation"] == f"https://links.example.org/{payload['key']}.txt"
    assert indexnow.run(sessions, site.ctx, http=http) == 0  # nothing new since

    from starlette.testclient import TestClient

    from newspilot.web import create_app

    client = TestClient(create_app(sessions, store=site.store, cms_factory=site.cms))
    assert client.get(f"/{payload['key']}.txt", headers={"host": "links.example.org"}).text == payload["key"]
    assert client.get("/0123456789abcdef.txt", headers={"host": "links.example.org"}).status_code == 404


# ── Slack batches ───────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_story_ideas_go_to_slack_in_batches(sessions, site):
    with tenant_session(sessions, site.ctx) as s:
        settings.put(s, slack.CHANNEL_SETTING, "C0TESTCHAN1")
        settings.put(s, "slack.post_every_minutes", 30)
        site.store.put(s, slack.BOT_KEY_NAME, "xoxb-test")
        for n in range(2):
            lead, _ = leads.get_or_create(s, source_url=f"https://n.example/idea{n}", title=f"Idea {n}", score=7)
            leads.set_status(s, lead.id, "shortlisted")
    fake = FakeSlack()
    assert slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store).posted == 2
    with tenant_session(sessions, site.ctx) as s:
        lead, _ = leads.get_or_create(s, source_url="https://n.example/idea9", title="Later idea", score=7)
        leads.set_status(s, lead.id, "shortlisted")
    assert slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store).posted == 0  # too soon
    with tenant_session(sessions, site.ctx) as s:
        s.execute(update(LeadNotice).values(posted_at=LeadNotice.posted_at - dt.timedelta(minutes=31)))
    assert slack.post_new_ideas(sessions, site.ctx, client_factory=fake, store=site.store).posted == 1
