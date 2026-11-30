# SPDX-License-Identifier: AGPL-3.0-only
"""Refreshing an article: only NewsPilot AI's live articles, only fresh reporting, and the same checks and approval
as an update. With nothing new, the article is left as it is."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest
from sqlalchemy import func, select

from newspilot import directus, drafting, gate, refresh, research, sources, workflow
from newspilot.db import Article, ArticleRevision, Lead, ResearchSource, Tenant
from newspilot.search import SearchResult
from newspilot.tenancy import tenant_session
from tests import test_admin, test_followups
from tests.test_admin import EDITOR_PW, HOST
from tests.test_followups import NEW_SOURCE, OLD_SOURCE, FakeLLM, _live_article, _state, _words

panel, site = test_admin.panel, test_followups.site  # shared fixtures

DOMAIN = "news.example.com"
ADDRESS = f"https://{DOMAIN}/city/council-plans-a-vote"
FRESH = NEW_SOURCE  # the report FakeLLM links to


class FakeSearch:
    def __init__(self, results):
        self.results, self.days = results, None

    def news(self, session, query, *, days, limit, lead_id=None):
        self.days = days
        return self.results

    def contents(self, session, url, *, lead_id=None):
        return None


def _result(url, title="Council vote result", words=300, about="council vote"):
    return SearchResult(url, title, f"{about} {_words('fresh', words)}", dt.datetime.now(dt.UTC))


def _person(ctx):
    return dataclasses.replace(ctx, actor="user:panel:editor")


@pytest.fixture
def live(sessions, site):
    with tenant_session(sessions, site.ctx) as s:
        s.get(Tenant, site.ctx.tenant_id).domain = DOMAIN
    article_id, item_id = _live_article(sessions, site)
    yield article_id, item_id
    with tenant_session(sessions, site.ctx) as s:
        s.get(Tenant, site.ctx.tenant_id).domain = None


def _ask(sessions, site, address=ADDRESS):
    with tenant_session(sessions, _person(site.ctx)) as s:
        return refresh.request(s, address).id


@pytest.mark.usefixtures("database")
def test_only_newspilots_live_articles_on_this_site_can_be_refreshed(sessions, site, live):
    article_id, _ = live
    with tenant_session(sessions, _person(site.ctx)) as s:
        for address, why in (
            ("https://elsewhere.example.org/city/council-plans-a-vote", "not on this site"),
            (f"https://{DOMAIN}/city/written-by-hand-in-directus", "Only articles NewsPilot AI wrote"),
            (f"https://{DOMAIN}/sport/council-plans-a-vote", "Only articles NewsPilot AI wrote"),
            (f"https://{DOMAIN}/city", "not an article address"),
            ("", "Paste the address"),
        ):
            with pytest.raises(refresh.RefreshError, match=why):
                refresh.request(s, address)
    with tenant_session(sessions, site.ctx) as s, pytest.raises(PermissionError):
        refresh.request(s, ADDRESS)  # only a person can ask

    lead_id = _ask(sessions, site, f"www.{DOMAIN}/city/council-plans-a-vote")
    with tenant_session(sessions, site.ctx) as s:
        lead = s.get(Lead, lead_id)
        assert (lead.kind, lead.status, lead.follow_up_of, lead.approved_by, lead.source_url) == (
            "refresh", "approved", article_id, "user:panel:editor", ADDRESS
        )  # fmt: skip
    with tenant_session(sessions, _person(site.ctx)) as s, pytest.raises(refresh.RefreshError, match="already"):
        refresh.request(s, "/city/council-plans-a-vote")  # one at a time; a path works too


@pytest.mark.usefixtures("database")
def test_a_refresh_uses_only_fresh_reporting_and_waits_for_an_editor(sessions, site, live):
    article_id, item_id = live
    with tenant_session(sessions, site.ctx) as s:
        sources.set_rule(s, "blocked.example.org", "block")
        s.get(Article, article_id).first_published_at = func.now() - dt.timedelta(days=40)
    lead_id = _ask(sessions, site)
    search = FakeSearch([
        _result(f"https://{DOMAIN}/city/other-story"),  # the site's own page
        _result(OLD_SOURCE),  # already used by the article
        _result("https://blocked.example.org/vote"),  # a blocked outlet
        _result("https://off.example.net/x", title="Recipe for soup", about="tomato soup"),  # not about it
        _result(FRESH),
    ])  # fmt: skip
    result = research.run_for_lead(sessions, site.ctx, lead_id, fetcher=None, search=search)
    assert result.status == "ready" and search.days == 41
    with tenant_session(sessions, site.ctx) as s:
        assert [r.url for r in s.scalars(select(ResearchSource).where(ResearchSource.lead_id == lead_id))] == [FRESH]

    llm = FakeLLM()
    prompts = []
    complete = llm.complete
    llm.complete = lambda s, stage, messages, **kw: (prompts.append(messages[0]["content"]),
                                                     complete(s, stage, messages, **kw))[1]  # fmt: skip
    assert drafting.draft_lead(sessions, site.ctx, lead_id, llm).status == "updated"
    assert "REFRESH THE ARTICLE" in prompts[0]
    art, rev, _, _ = _state(sessions, site.ctx, article_id)
    assert rev.origin == "update" and art.status == "in_review" and art.published_revision_id != rev.id
    with tenant_session(sessions, site.ctx) as s:
        assert refresh.recent(s)[0]["state"] == "Being checked"
        assert s.scalar(select(func.count()).select_from(Article)) == 1  # never a new article

    checked = gate.check_article(sessions, site.ctx, article_id, llm)
    assert checked.outcome == "passed", checked
    directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store)
    _, _, _, pub = _state(sessions, site.ctx, article_id)
    assert pub.update_version and site.cms.article(item_id)["content"] == "old"  # live text untouched
    with tenant_session(sessions, site.ctx) as s:
        assert refresh.recent(s)[0]["state"] == "Ready for review in Directus"


@pytest.mark.usefixtures("database")
def test_with_nothing_new_the_article_is_left_as_it_is(sessions, site, live):
    article_id, _ = live
    lead_id = _ask(sessions, site)
    search = FakeSearch([_result(OLD_SOURCE), _result("https://thin.example.net/v", words=40)])
    assert research.run_for_lead(sessions, site.ctx, lead_id, fetcher=None, search=search).status == "nothing_new"
    with tenant_session(sessions, site.ctx) as s:
        lead = s.get(Lead, lead_id)
        assert (lead.status, lead.research_status) == ("expired", "nothing_new")
        assert s.scalar(select(func.count()).select_from(ArticleRevision)) == 1
        assert refresh.recent(s)[0]["state"] == "Left as it is"
    _ask(sessions, site)  # and it can be asked again later


@pytest.mark.usefixtures("database")
def test_when_the_model_finds_nothing_worth_changing_nothing_changes(sessions, site, live):
    article_id, _ = live
    lead_id = _ask(sessions, site)
    research.run_for_lead(sessions, site.ctx, lead_id, fetcher=None, search=FakeSearch([_result(FRESH)]))

    class Unchanged(FakeLLM):
        def complete(self, session, stage, messages, **kw):
            return type("R", (), {"text": "NO CHANGE.", "key_source": "platform"})()

    assert drafting.draft_lead(sessions, site.ctx, lead_id, Unchanged()).status == "unchanged"
    art, rev, _, _ = _state(sessions, site.ctx, article_id)
    assert art.status == "published" and rev.number == 1
    with tenant_session(sessions, site.ctx) as s:
        assert s.get(Lead, lead_id).status == "expired"


@pytest.mark.usefixtures("database")
def test_a_refresh_never_becomes_a_new_article(sessions, site, live):
    article_id, _ = live
    lead_id = _ask(sessions, site)
    research.run_for_lead(sessions, site.ctx, lead_id, fetcher=None, search=FakeSearch([_result(FRESH)]))
    with tenant_session(sessions, _person(site.ctx)) as s:
        workflow.unpublish(s, article_id, "taken down")
    for regenerate in (False, True):
        result = drafting.draft_lead(sessions, site.ctx, lead_id, FakeLLM(), regenerate=regenerate)
        assert result.status == "unchanged" or result.status == "failed"
    with tenant_session(sessions, site.ctx) as s:
        assert s.scalar(select(func.count()).select_from(Article)) == 1
        assert s.get(Lead, lead_id).status == "expired"


@pytest.mark.usefixtures("database")
def test_editors_ask_for_a_refresh_in_the_panel(panel, sessions):
    panel.login("ed@example.org", EDITOR_PW)
    page = panel.client.get("/admin/refresh", headers={"host": HOST})
    assert page.status_code == 200 and "Refresh an article" in page.text and "No refreshes yet" in page.text
    refused = panel.post("/admin/refresh", {"url": "https://elsewhere.example.org/a/b"})
    assert "not on this site" in refused.text
    with tenant_session(sessions, panel.ctx) as s:
        assert s.scalar(select(func.count()).select_from(Lead)) == 0
