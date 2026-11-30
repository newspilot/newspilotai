# SPDX-License-Identifier: AGPL-3.0-only
"""Follow-up stories: a new development updates the published article, after a check and a person's approval."""

from __future__ import annotations

import dataclasses
import json

import pytest
from sqlalchemy import select

from newspilot import directus, directus_schema, drafting, gate, leads, publish_mode, scoring, settings, workflow
from newspilot.db import (
    Approval,
    Article,
    ArticlePublication,
    ArticleRevision,
    Category,
    Lead,
    ResearchSource,
)
from newspilot.secret_store import SecretStore
from newspilot.tenancy import tenant_session
from tests.test_directus import URL, FakeDirectus

ALL_TICKED = dict.fromkeys(workflow.REQUIRED_CHECKLIST, True)
OLD_SOURCE, NEW_SOURCE = "https://news.example.org/plan", "https://other.example.net/vote"


def test_scoring_reads_which_article_an_item_updates():
    reply = json.dumps({"items": [
        {"n": 1, "interest": 3, "news": 3, "reader": 3, "update_of": "A2", "reason": "the vote happened"},
        {"n": 2, "interest": 3, "news": 3, "reader": 3, "update_of": "A9", "reason": "out of range"},
        {"n": 3, "interest": 3, "news": 3, "reader": 3, "update_of": "drop table", "reason": "garbage"},
    ]})  # fmt: skip
    parsed = scoring.parse_reply(reply, 3, set(), live=3)
    assert [parsed[n]["update_of"] for n in (1, 2, 3)] == [2, None, None]
    site = {"site_name": "S", "audience": "", "language": "en", "categories": [], "recent": [],
            "live": [(None, "Council plans a vote"), (None, "Bridge closes")]}  # fmt: skip
    assert "A2: Bridge closes" in scoring.build_prompt(site, [])


def _words(prefix, n):
    return " ".join(f"{prefix}{i}" for i in range(n))


class FakeLLM:
    """Writes the update (with the new source linked) and passes the review."""

    def __init__(self):
        self.calls = []

    def complete(self, session, stage, messages, **kw):
        self.calls.append(stage)
        if stage in ("draft", "rewrite"):
            body = (f'<p>Update: the council voted, <a href="{NEW_SOURCE}">Other reported</a>.</p>'
                    + "".join(f"<p>{_words(f'u{p}w', 60)}</p>" for p in range(8)))  # fmt: skip
            return type("R", (), {"text": body, "key_source": "platform"})()
        review = {"claims": [], "scores": dict.fromkeys(("accuracy", "value", "clarity", "attribution"), 4),
                  "issues": [], "gain": 3, "adds": "the result", "missing": ""}  # fmt: skip
        return type("R", (), {"text": json.dumps(review), "key_source": "platform"})()


@pytest.fixture
def site(sessions, two_tenants, keys):
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    store = SecretStore(keys)
    with tenant_session(sessions, ctx) as s:
        settings.put(s, directus.URL_SETTING, URL)
        store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
    cms = FakeDirectus({c.name: {f.name for f in c.fields} for c in directus_schema.LAYOUT})
    cms.data[directus_schema.CATEGORIES] = {10: {"id": 10, "name": "City", "slug": "city"}}
    directus.sync(sessions, ctx, cms)
    return dataclasses.make_dataclass("Site", ["ctx", "store", "cms"])(ctx, store, cms)


def _source(s, ctx, lead_id, url, words):
    s.add(ResearchSource(tenant_id=ctx.tenant_id, lead_id=lead_id, url=url, url_hash=url[-30:].rjust(64, "0"),
                         outlet=url.split("/")[2], role="original", body=words, words=len(words.split()),
                         fetched_via="direct"))  # fmt: skip


def _live_article(sessions, site, *, auto=False):
    """A published article, approved by a person and live in Directus."""
    person = dataclasses.replace(site.ctx, actor="user:editor")
    with tenant_session(sessions, person) as s:
        cat = s.scalars(select(Category)).one()
        lead, _ = leads.get_or_create(s, source_url=OLD_SOURCE, title="Council plans a vote")
        leads.approve(s, lead.id, cat.id)
        if auto:
            publish_mode.set_site_mode(s, "auto")
        _source(s, site.ctx, lead.id, OLD_SOURCE, _words("old", 300))
        body = f'<p>The council plans a vote, <a href="{OLD_SOURCE}">News</a>.</p>'
        art = workflow.create_article(
            s, title="Council plans a vote", standfirst="A vote is due.", lead_id=lead.id, body_html=body
        )
        workflow.submit_for_review(s, art.id)
        workflow.approve(s, art.id, art.current_revision_id, ALL_TICKED)
        workflow.mark_published(s, art.id)
        live = {"slug": "council-plans-a-vote", "status": "published", "content": "old",
                "review_checklist": list(ALL_TICKED)}  # fmt: skip
        item = site.cms.create(directus_schema.ARTICLES, live)
        s.add(ArticlePublication(article_id=art.id, tenant_id=site.ctx.tenant_id, target="directus",
                                 external_id=str(item["id"]), slug="council-plans-a-vote",
                                 sent_revision_id=art.current_revision_id, remote_status="published",
                                 remote_updated_at=item["date_updated"]))  # fmt: skip
        return art.id, item["id"]


def _follow_up(sessions, site, article_id):
    with tenant_session(sessions, dataclasses.replace(site.ctx, actor="user:editor")) as s:
        lead, _ = leads.get_or_create(s, source_url=NEW_SOURCE, title="Council votes yes")
        lead.follow_up_of = article_id
        leads.approve(s, lead.id, s.scalars(select(Category)).one().id)
        _source(s, site.ctx, lead.id, NEW_SOURCE, _words("new", 300))
        lead.research_status = "ready"
        return lead.id


def _state(sessions, ctx, article_id):
    with tenant_session(sessions, ctx) as s:
        art = s.get(Article, article_id)
        rev = s.get(ArticleRevision, art.current_revision_id)
        approvals = list(s.scalars(select(Approval).where(Approval.revision_id == rev.id)))
        pub = s.get(ArticlePublication, article_id)
        return art, rev, approvals, pub


@pytest.mark.usefixtures("database")
def test_an_update_waits_in_a_directus_version_until_an_editor_promotes_it(sessions, site):
    article_id, item_id = _live_article(sessions, site)
    lead_id = _follow_up(sessions, site, article_id)
    llm = FakeLLM()
    result = drafting.draft_lead(sessions, site.ctx, lead_id, llm)
    art, rev, _, _ = _state(sessions, site.ctx, article_id)
    assert result.status == "updated" and rev.origin == "update" and art.status == "in_review"
    assert art.published_revision_id != rev.id  # the live text is the old one until approved
    with tenant_session(sessions, site.ctx) as s:
        assert (
            s.get(Lead, lead_id).status == "drafted"
            and s.scalar(select(Article).where(Article.lead_id == lead_id)) is None
        )
        sources = {x["url"] for x in gate._context(s, site.ctx, article_id)["sources"]}
    assert {OLD_SOURCE, NEW_SOURCE} <= sources  # checked against the new reporting too

    assert gate.check_article(sessions, site.ctx, article_id, llm).outcome == "passed"
    out = directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store)
    _, _, _, pub = _state(sessions, site.ctx, article_id)
    assert out.drafts == 1 and pub.update_version and site.cms.article(item_id)["content"] == "old"  # live untouched
    assert "Update:" in site.cms.versions[pub.update_version]["data"]["content"]

    site.cms.promote(pub.update_version)  # the editor compares and promotes it
    out = directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store)
    art, rev, approvals, pub = _state(sessions, site.ctx, article_id)
    assert out.approved_in_cms == 1 and art.status == "published" and art.published_revision_id == rev.id
    assert approvals[-1].decision == "approved" and approvals[-1].approver.startswith("user:directus:")
    assert art.disclosure == "human_reviewed" and pub.update_version is None


@pytest.mark.usefixtures("database")
def test_in_auto_mode_a_checked_update_goes_live(sessions, site):
    article_id, item_id = _live_article(sessions, site, auto=True)
    lead_id = _follow_up(sessions, site, article_id)
    llm = FakeLLM()
    drafting.draft_lead(sessions, site.ctx, lead_id, llm)
    assert gate.check_article(sessions, site.ctx, article_id, llm).outcome == "auto_approved"
    out = directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store)
    art, rev, _, pub = _state(sessions, site.ctx, article_id)
    assert out.published == 1 and art.status == "published" and art.published_revision_id == rev.id
    item = site.cms.article(item_id)
    assert "Update:" in item["content"] and item["content_updated"] and pub.sent_revision_id == rev.id


@pytest.mark.usefixtures("database")
def test_a_follow_up_to_an_article_no_longer_live_becomes_a_new_article(sessions, site):
    article_id, _ = _live_article(sessions, site)
    with tenant_session(sessions, dataclasses.replace(site.ctx, actor="user:editor")) as s:
        workflow.unpublish(s, article_id, "taken down")
    lead_id = _follow_up(sessions, site, article_id)
    result = drafting.draft_lead(sessions, site.ctx, lead_id, FakeLLM())
    assert result.status in ("drafted", "held") and result.article_id != article_id
    with tenant_session(sessions, site.ctx) as s:
        assert s.get(Lead, lead_id).follow_up_of is None
