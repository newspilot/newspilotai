# SPDX-License-Identifier: AGPL-3.0-only
"""Research: the original report, related coverage, outlet rules, independence and the "enough to write"
rule. The web and the search provider are faked."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from newspilot import leads, research, sources
from newspilot.db import Lead, ResearchSource, UsageRecord
from newspilot.extract import page_from_html
from newspilot.llm.keys import KeyResolver
from newspilot.research import ResearchError
from newspilot.search import ExaSearch, SearchError, SearchResult
from newspilot.tenancy import tenant_session
from tests.fakes import FakeWeb

HEADLINE = "City council approves riverside housing budget"
FAKE_EXA = "exa-test-" + "e" * 24  # a fake credential: never a real one in tests
ORIGINAL = "https://original.example/news/council-budget"


def words(n, topic="council budget riverside housing"):
    return " ".join([topic] + [f"detail{i}" for i in range(n)])


def article_html(n_words, site="Original Times", extra=""):
    body = "".join(f"<p>{words(40)}</p>" for _ in range(n_words // 44 + 1))
    return (
        f'<html><head><meta property="og:site_name" content="{site}"><title>Council budget</title>'
        f'<meta property="article:published_time" content="2026-11-29T08:00:00Z"></head><body>'
        f"<nav>Menu Home Sport</nav><script>var x = 1;</script>{body}{extra}<footer>Footer</footer></body></html>"
    )


class FakeSearch:
    name = "fake"

    def __init__(self, results=(), contents=None, fail=False):
        self.results, self.contents_text, self.fail = list(results), contents, fail
        self.contents_calls: list[str] = []

    def news(self, session, query, *, days, limit, lead_id=None):
        if self.fail:
            raise SearchError("down")
        return self.results

    def contents(self, session, url, *, lead_id=None):
        self.contents_calls.append(url)
        return self.contents_text


def related(host, n_words, title=HEADLINE, topic="council budget riverside housing"):
    return SearchResult(f"https://{host}/story", title, words(n_words, topic), None)


@pytest.fixture
def ctx(two_tenants):
    return dataclasses.replace(two_tenants[0], actor="system:research")


def _approved_lead(sessions, ctx, url=ORIGINAL, **kw):
    with tenant_session(sessions, ctx) as s:
        lead, _ = leads.get_or_create(s, source_url=url, title=HEADLINE, outlet=kw.pop("outlet", None), **kw)
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:editor")) as s:
        leads.approve(s, lead.id)
    return lead.id


def _run(sessions, ctx, lead_id, web, search):
    return research.run_for_lead(sessions, ctx, lead_id, fetcher=web.fetcher(), search=search)


# ── extraction (no database) ────────────────────────────────────────────────────────────────────────────────────


def test_page_text_and_metadata():
    page = page_from_html(article_html(100))
    assert page.site_name == "Original Times" and page.published_at.isoformat() == "2026-11-29T08:00:00+00:00"
    assert "Menu" not in page.text and "var x" not in page.text and "Footer" not in page.text
    assert page.words >= 100


@pytest.mark.parametrize(
    "headline,title,ok",
    [
        (HEADLINE, "Riverside housing budget passes council", True),
        (HEADLINE, "Weekend weather forecast", False),
        ("Short title", "Anything at all", True),  # too few words to judge: nothing filtered
        ("市议会批准预算", "完全不同的内容", True),  # no spaces between words: nothing filtered
    ],
)
def test_relevance(headline, title, ok):
    assert research.relevant(headline, title, "") is ok


# ── research against the database ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_ready_with_original_and_one_independent_report(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (200, {"content-type": "text/html; charset=utf-8"}, article_html(400))})
    search = FakeSearch(
        [
            related("other.example", 200),
            related("third.example", 50),
            related("unrelated.example", 300, title="Weekend weather forecast", topic="sunny spells and showers"),
        ]
    )
    result = _run(sessions, ctx, lead_id, web, search)
    assert result.status == "ready" and "1 independent report" in result.note
    with tenant_session(sessions, ctx) as s:
        stored = research.pack(s, lead_id)
        lead = s.get(Lead, lead_id)
    assert [r.outlet for r in stored] == ["original.example", "other.example", "third.example"]
    assert stored[0].role == "original" and stored[0].outlet_name == "Original Times" and stored[0].words >= 300
    assert stored[0].fetched_via == "direct" and search.contents_calls == []
    assert lead.research_status == "ready" and lead.researched_at is not None


@pytest.mark.usefixtures("database")
def test_two_independent_reports_are_enough_without_the_original(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (403, {}, "forbidden")})
    search = FakeSearch([related("a.example", 200), related("b.example", 180)], contents=words(500))
    result = _run(sessions, ctx, lead_id, web, search)
    assert result.status == "ready" and result.note.startswith("2 independent reports")
    assert search.contents_calls == []  # a 403 is the site saying no: not worked around


@pytest.mark.usefixtures("database")
def test_not_enough_coverage_waits(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (200, {}, article_html(120))})
    result = _run(sessions, ctx, lead_id, web, FakeSearch([related("a.example", 200)]))
    assert result.status == "waiting" and "waiting for more coverage" in result.note
    with tenant_session(sessions, ctx) as s:
        assert s.get(Lead, lead_id).research_status == "waiting"


@pytest.mark.usefixtures("database")
def test_same_outlet_never_counts_as_independent(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx, outlet="original.example")
    web = FakeWeb({ORIGINAL: (200, {}, article_html(400))})
    search = FakeSearch(
        [
            SearchResult("https://original.example/other-story", HEADLINE, words(300), None),
            related("a.example", 100),
            related("a.example", 250),
        ]
    )  # two from a.example: one kept
    result = _run(sessions, ctx, lead_id, web, search)
    outlets = [f.outlet for f in result.sources]
    assert outlets == ["original.example", "a.example"] and result.sources[1].words >= 250
    assert result.status == "ready"


@pytest.mark.usefixtures("database")
def test_outlet_rules(sessions, ctx):
    with tenant_session(sessions, ctx) as s:
        sources.set_rule(s, "blocked.example", "block")
        sources.set_rule(s, "paywall.example", "link_only")
        sources.set_rule(s, "agency.example", "allow")
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (200, {}, article_html(400))})
    search = FakeSearch(
        [
            related("blocked.example", 300),
            related("paywall.example", 300),
            related("agency.example", 160),
            related("other.example", 400),
        ]
    )
    result = _run(sessions, ctx, lead_id, web, search)
    by_outlet = {f.outlet: f for f in result.sources}
    assert "blocked.example" not in by_outlet
    assert by_outlet["paywall.example"].link_only and by_outlet["paywall.example"].text == ""
    assert by_outlet["agency.example"].role == "official"
    assert [f.outlet for f in result.sources][1] == "agency.example"  # official sources come first
    with tenant_session(sessions, ctx) as s:
        paywalled = s.scalars(select(ResearchSource).where(ResearchSource.outlet == "paywall.example")).one()
    assert paywalled.body is None and paywalled.words == 0  # a link-only outlet's text is never stored


@pytest.mark.usefixtures("database")
def test_link_only_original_is_never_fetched(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx, link_only=True)
    web = FakeWeb({ORIGINAL: (200, {}, article_html(400))})
    search = FakeSearch([related("a.example", 200), related("b.example", 200)], contents=words(500))
    result = _run(sessions, ctx, lead_id, web, search)
    assert result.sources[0].link_only and result.sources[0].words == 0
    assert web.hits(ORIGINAL) == 0 and search.contents_calls == [] and result.status == "ready"


@pytest.mark.usefixtures("database")
def test_tdm_opt_out_makes_the_original_a_citation(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (200, {"tdm-reservation": "1"}, article_html(400))})
    result = _run(sessions, ctx, lead_id, web, FakeSearch([related("a.example", 200)]))
    assert result.sources[0].link_only and result.status == "waiting"


@pytest.mark.usefixtures("database")
@pytest.mark.parametrize("status,fallback", [(503, True), (500, True), (401, False), (429, False), (451, False)])
def test_provider_crawler_is_used_only_after_technical_failures(sessions, ctx, status, fallback):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (status, {}, "")})
    search = FakeSearch([related("a.example", 200)], contents=words(400))
    result = _run(sessions, ctx, lead_id, web, search)
    assert (search.contents_calls == [ORIGINAL]) is fallback
    assert (result.sources[0].fetched_via == "search") is fallback


@pytest.mark.usefixtures("database")
def test_robots_disallow_is_not_worked_around(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb(
        {
            "https://original.example/robots.txt": (200, {}, "User-agent: *\nDisallow: /news/\n"),
            ORIGINAL: (200, {}, article_html(400)),
        }
    )
    search = FakeSearch([related("a.example", 200)], contents=words(400))
    result = _run(sessions, ctx, lead_id, web, search)
    assert web.hits(ORIGINAL) == 0 and search.contents_calls == [] and result.sources[0].words == 0


@pytest.mark.usefixtures("database")
def test_javascript_page_falls_back_to_the_provider(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (200, {}, "<html><body><div id=app></div><script>render()</script></body></html>")})
    search = FakeSearch([related("a.example", 200)], contents=words(400))
    result = _run(sessions, ctx, lead_id, web, search)
    assert result.sources[0].fetched_via == "search" and result.status == "ready"


@pytest.mark.usefixtures("database")
def test_search_outage_is_noted_and_research_can_rerun(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    web = FakeWeb({ORIGINAL: (200, {}, article_html(400))})
    first = _run(sessions, ctx, lead_id, web, FakeSearch(fail=True))
    assert first.status == "waiting" and "news search unavailable" in first.note
    second = _run(sessions, ctx, lead_id, web, FakeSearch([related("a.example", 200)]))
    assert second.status == "ready"
    with tenant_session(sessions, ctx) as s:  # the second run replaced the first
        assert len(research.pack(s, lead_id)) == 2


@pytest.mark.usefixtures("database")
def test_only_approved_leads_are_researched(sessions, ctx):
    with tenant_session(sessions, ctx) as s:
        lead, _ = leads.get_or_create(s, source_url="https://x.example/unapproved", title=HEADLINE)
    with pytest.raises(ResearchError, match="approved"):
        _run(sessions, ctx, lead.id, FakeWeb(), FakeSearch())


@pytest.mark.usefixtures("database")
def test_database_never_stores_link_only_text(sessions, ctx):
    lead_id = _approved_lead(sessions, ctx)
    with (
        pytest.raises(IntegrityError, match="ck_research_sources_link_only_no_text"),
        tenant_session(sessions, ctx) as s,
    ):
        s.execute(
            text(
                "INSERT INTO research_sources (tenant_id, lead_id, url, url_hash, outlet, role, link_only, "
                "body, words, fetched_via) VALUES (:t, :l, 'https://p.example/x', :h, 'p.example', "
                "'related', true, 'copied text', 2, 'search')"
            ),
            {"t": ctx.tenant_id, "l": lead_id, "h": "a" * 64},
        )


# ── the Exa adapter ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_exa_adapter_sends_the_key_and_records_usage(sessions, ctx):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "requestId": "r1",
                    "costDollars": {"total": 0.005},
                    "results": [
                        {
                            "url": "https://a.example/s",
                            "title": "T",
                            "text": "body",
                            "publishedDate": "2026-11-29T07:00:00Z",
                        },
                        {"url": "javascript:alert(1)", "title": "bad"},
                    ],
                },
            )
        return httpx.Response(500, json={})

    exa = ExaSearch(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        keys=KeyResolver(env={"NEWSPILOT_EXA_API_KEY": FAKE_EXA}),
    )
    lead_id = _approved_lead(sessions, ctx)
    with tenant_session(sessions, ctx) as s:
        [r] = exa.news(s, HEADLINE, days=14, limit=8, lead_id=lead_id)
        with pytest.raises(SearchError):
            exa.contents(s, ORIGINAL, lead_id=lead_id)
    assert r.outlet == "a.example" and r.published_at.isoformat() == "2026-11-29T07:00:00+00:00"
    assert seen[0].headers["x-api-key"] == FAKE_EXA
    body = json.loads(seen[0].content)
    assert body["category"] == "news" and body["numResults"] == 8
    with tenant_session(sessions, ctx) as s:
        recs = list(s.scalars(select(UsageRecord).order_by(UsageRecord.id)))
    assert [(u.kind, u.model, u.ok, u.lead_id) for u in recs] == [
        ("search", "search", True, lead_id),
        ("search", "contents", False, lead_id),
    ]
    assert float(recs[0].cost_usd) == 0.005
