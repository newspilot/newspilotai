# SPDX-License-Identifier: AGPL-3.0-only
"""The safe fetcher, sources and outlet rules, and the scout. The web is faked: a fake resolver and scripted
HTTP responses. Nothing goes out to the network."""

from __future__ import annotations

import dataclasses
import datetime as dt
import email.utils

import httpx
import pytest
from sqlalchemy import select

from newspilot import scout, sources
from newspilot.db import Lead, Source
from newspilot.fetch import Fetcher, FetchError, is_public_address
from newspilot.tenancy import tenant_session

NOW = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.UTC)
PUBLIC = "93.184.216.34"


class FakeWeb:
    """Serves scripted responses per URL and counts requests. Unknown URLs get 404."""

    def __init__(self, pages=None, addresses=None):
        self.pages = dict(pages or {})
        self.addresses = addresses or {}
        self.requests: list[httpx.Request] = []

    def resolve(self, host, port):
        return self.addresses.get(host, [PUBLIC])

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, headers, body = self.pages.get(str(request.url), (404, {}, b"not found"))
        return httpx.Response(status, headers=headers, content=body if isinstance(body, bytes) else body.encode())

    def fetcher(self, **kw):
        return Fetcher(http=httpx.Client(transport=httpx.MockTransport(self.handler)), resolver=self.resolve, **kw)

    def hits(self, url):
        return sum(1 for r in self.requests if str(r.url) == url)


def rfc822(when: dt.datetime) -> str:
    return email.utils.format_datetime(when)


def feed(*items: str) -> str:
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>Example</title>{"".join(items)}</channel></rss>'


def item(title, link, published=None, summary=""):
    date = f"<pubDate>{rfc822(published)}</pubDate>" if published else ""
    return f"<item><title>{title}</title><link>{link}</link>{date}<description>{summary}</description></item>"


FRESH = NOW - dt.timedelta(hours=3)
OLD = NOW - dt.timedelta(days=10)


# ── fetcher ─────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "address,public",
    [
        ("93.184.216.34", True),
        ("127.0.0.1", False),
        ("10.0.0.5", False),
        ("192.168.1.10", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("fd00::1", False),
        ("2606:4700::1111", True),
        ("224.0.0.1", False),
    ],
)
def test_public_address_check(address, public):
    assert is_public_address(address) is public


def test_internal_addresses_are_refused():
    web = FakeWeb(addresses={"intranet.example": ["10.1.2.3"], "meta.example": ["169.254.169.254"]})
    for url in ("http://intranet.example/feed", "http://meta.example/latest/meta-data", "http://127.0.0.1/x"):
        with pytest.raises(FetchError) as e:
            web.fetcher().get(url)
        assert e.value.reason == "blocked_address"
    assert web.requests == []  # refused before any connection


def test_redirect_to_an_internal_address_is_refused():
    web = FakeWeb(
        {"https://public.example/feed": (302, {"location": "http://internal.example/admin"}, b"")},
        addresses={"internal.example": ["192.168.0.2"]},
    )
    with pytest.raises(FetchError) as e:
        web.fetcher().get("https://public.example/feed")
    assert e.value.reason == "blocked_address"


@pytest.mark.parametrize("url", ["ftp://example.org/x", "file:///etc/passwd", "javascript:alert(1)", "not a url"])
def test_only_http_and_https(url):
    with pytest.raises(FetchError) as e:
        FakeWeb().fetcher().get(url)
    assert e.value.reason == "bad_url"


def test_robots_txt_is_respected_and_cached():
    web = FakeWeb(
        {
            "https://site.example/robots.txt": (200, {}, "User-agent: NewsPilotAI\nDisallow: /private/\n"),
            "https://site.example/public/feed": (200, {}, "<rss/>"),
        }
    )
    f = web.fetcher()
    assert f.get("https://site.example/public/feed").status == 200
    with pytest.raises(FetchError) as e:
        f.get("https://site.example/private/feed")
    assert e.value.reason == "robots"
    assert web.hits("https://site.example/robots.txt") == 1  # fetched once per site


@pytest.mark.parametrize("robots_status,allowed", [(404, True), (403, True), (503, False)])
def test_robots_txt_status_rules_follow_rfc_9309(robots_status, allowed):
    web = FakeWeb(
        {"https://site.example/robots.txt": (robots_status, {}, ""), "https://site.example/feed": (200, {}, "<rss/>")}
    )
    if allowed:
        assert web.fetcher().get("https://site.example/feed").status == 200
    else:
        with pytest.raises(FetchError, match="robots"):
            web.fetcher().get("https://site.example/feed")


def test_size_limit():
    web = FakeWeb({"https://big.example/feed": (200, {}, b"x" * 2000)})
    with pytest.raises(FetchError) as e:
        web.fetcher(max_bytes=1000).get("https://big.example/feed")
    assert e.value.reason == "too_large"


def test_conditional_request_user_agent_and_tdm_header():
    web = FakeWeb({"https://site.example/feed": (304, {"tdm-reservation": "1"}, b"")})
    result = web.fetcher().get("https://site.example/feed", etag='"abc"', last_modified="Sat, 28 Nov 2026 10:00:00 GMT")
    assert result.not_modified and result.tdm_reserved
    sent = [r for r in web.requests if r.url.path == "/feed"][0]
    assert sent.headers["If-None-Match"] == '"abc"' and "NewsPilotAI/" in sent.headers["User-Agent"]


# ── freshness ───────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "published,link,stale",
    [
        (FRESH, "https://x.example/a", False),
        (OLD, "https://x.example/a", True),
        (None, "https://x.example/2019/03/26/story", True),
        (None, "https://x.example/news/march-26-2021-story", True),
        (None, "https://x.example/news/remembering-the-2018-final", False),  # a lone year is not a date
        (None, "https://x.example/2026/11/28/story", False),
    ],
)
def test_stale_reason(published, link, stale):
    assert bool(scout.stale_reason(published, link, NOW, 72)) is stale


# ── scouting against the database ───────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def ctx(two_tenants):
    return dataclasses.replace(two_tenants[0], actor="system:scout")


FEED_URL = "https://news.example.org/feed.xml"


def _standard_feed():
    return feed(
        item(
            "Fresh story &amp; more",
            "https://news.example.org/a/fresh?utm_source=rss",
            FRESH,
            "&lt;p&gt;What &lt;b&gt;happened&lt;/b&gt;&lt;/p&gt;",
        ),
        item("Same story again", "https://news.example.org/a/fresh", FRESH),
        item("Old story", "https://news.example.org/old", OLD),
        item("Undated but old address", "https://news.example.org/2019/03/26/thing"),
        item("Relative link, undated", "/relative/path"),
        item("", "https://news.example.org/no-title", FRESH),
        item("From a blocked outlet", "https://bad.example.net/x", FRESH),
        item("Behind a paywall", "https://www.paywall.example.com/y", FRESH),
    )


@pytest.mark.usefixtures("database")
def test_scout_creates_leads_from_fresh_items(sessions, ctx):
    web = FakeWeb({FEED_URL: (200, {"etag": '"v1"'}, _standard_feed())})
    with tenant_session(sessions, ctx) as s:
        src = sources.add(s, FEED_URL, "Example News")
        sources.set_rule(s, "bad.example.net", "block")
        sources.set_rule(s, "https://paywall.example.com", "link_only", note="paywalled")
    result = scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW)
    assert result.status == "ok" and result.new_leads == 3
    assert result.skipped == {"repeat_in_feed": 1, "stale": 2, "no_title": 1, "blocked_outlet": 1}
    with tenant_session(sessions, ctx) as s:
        found = {lead.title: lead for lead in s.scalars(select(Lead))}
        source = s.get(Source, src.id)
    fresh = found["Fresh story & more"]
    assert fresh.summary == "What happened" and fresh.outlet == "news.example.org" and fresh.source_id == src.id
    assert fresh.published_at == FRESH.replace(microsecond=0) and fresh.link_only is False
    assert found["Relative link, undated"].source_url == "https://news.example.org/relative/path"
    assert found["Behind a paywall"].link_only is True
    assert source.last_status == "ok" and source.etag == '"v1"' and source.consecutive_failures == 0


@pytest.mark.usefixtures("database")
def test_scouting_again_creates_nothing_new(sessions, ctx):
    web = FakeWeb({FEED_URL: (200, {}, _standard_feed())})
    with tenant_session(sessions, ctx) as s:
        src = sources.add(s, FEED_URL)
    first = scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW)
    second = scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW)
    assert first.new_leads == 4 and second.new_leads == 0 and second.skipped["already_a_lead"] == 4


@pytest.mark.usefixtures("database")
def test_unchanged_feed_is_cheap(sessions, ctx):
    web = FakeWeb({FEED_URL: (200, {"etag": '"v1"'}, _standard_feed())})
    with tenant_session(sessions, ctx) as s:
        src = sources.add(s, FEED_URL)
    scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW)
    web.pages[FEED_URL] = (304, {}, b"")
    assert scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW).status == "not_modified"
    assert web.requests[-1].headers["If-None-Match"] == '"v1"'


@pytest.mark.usefixtures("database")
def test_a_failing_source_is_recorded_and_does_not_stop_others(sessions, ctx):
    good = "https://good.example/feed"
    web = FakeWeb(
        {
            "https://broken.example/feed": (500, {}, "oops"),
            "https://html.example/page": (200, {}, "<html><body>Not a feed</body></html>"),
            good: (200, {}, feed(item("Good story", "https://good.example/story", FRESH))),
        },
        addresses={"internal.example": ["10.0.0.9"]},
    )
    with tenant_session(sessions, ctx) as s:
        ids = [
            sources.add(s, u).id
            for u in ("https://broken.example/feed", "https://html.example/page", "http://internal.example/feed", good)
        ]
    results = {r.source_id: r for r in scout.run_all(sessions, ctx, web.fetcher())}
    assert [results[i].status for i in ids] == ["failed", "failed", "failed", "ok"]
    with tenant_session(sessions, ctx) as s:
        statuses = [s.get(Source, i).last_status for i in ids]
        failures = [s.get(Source, i).consecutive_failures for i in ids]
    assert statuses == ["failed:http_500", "failed:not_a_feed", "failed:blocked_address", "ok"]
    assert failures == [1, 1, 1, 0]


@pytest.mark.usefixtures("database")
def test_feed_that_opts_out_of_text_mining_makes_its_own_items_link_only(sessions, ctx):
    web = FakeWeb(
        {
            FEED_URL: (
                200,
                {"tdm-reservation": "1"},
                feed(
                    item("Own story", "https://news.example.org/own", FRESH),
                    item("Story elsewhere", "https://other.example/elsewhere", FRESH),
                ),
            )
        }
    )
    with tenant_session(sessions, ctx) as s:
        src = sources.add(s, FEED_URL)
    scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW)
    with tenant_session(sessions, ctx) as s:
        flags = {lead.title: lead.link_only for lead in s.scalars(select(Lead))}
    assert flags == {"Own story": True, "Story elsewhere": False}


@pytest.mark.usefixtures("database")
def test_disabled_and_blocked_sources_are_skipped(sessions, ctx):
    web = FakeWeb({FEED_URL: (200, {}, _standard_feed())})
    with tenant_session(sessions, ctx) as s:
        disabled = sources.add(s, FEED_URL)
        sources.set_enabled(s, disabled.id, False)
        blocked = sources.add(s, "https://blocked.example/feed")
        sources.set_rule(s, "blocked.example", "block")
    assert scout.run_source(sessions, ctx, disabled.id, web.fetcher(), now=NOW).status == "skipped"
    assert scout.run_source(sessions, ctx, blocked.id, web.fetcher(), now=NOW).status == "skipped"
    assert web.requests == []


@pytest.mark.usefixtures("database")
def test_freshness_window_is_an_operator_setting(sessions, ctx):
    from newspilot import settings

    web = FakeWeb({FEED_URL: (200, {}, feed(item("Ten days old", "https://news.example.org/ten", OLD)))})
    with tenant_session(sessions, ctx) as s:
        src = sources.add(s, FEED_URL)
        settings.put(s, "scout.max_age_hours", 24 * 14)
    assert scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW).new_leads == 1


# ── sources and outlet rules ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_sources_and_rules(sessions, ctx, two_tenants):
    with tenant_session(sessions, ctx) as s:
        a = sources.add(s, FEED_URL)
        assert sources.add(s, FEED_URL).id == a.id  # idempotent
        with pytest.raises(ValueError):
            sources.add(s, "ftp://news.example.org/feed")
        sources.set_rule(s, "example.com", "block")
        sources.set_rule(s, "news.example.com", "allow")
        rules = sources.rules_map(s)
        with pytest.raises(ValueError):
            sources.set_rule(s, "not a domain", "block")
    assert sources.rule_for(rules, "https://www.news.example.com/x") == "allow"  # most specific wins
    assert sources.rule_for(rules, "https://sport.example.com/x") == "block"  # covered by example.com
    assert sources.rule_for(rules, "https://example.org/x") is None
    other = dataclasses.replace(two_tenants[1], actor="system:scout")
    with tenant_session(sessions, other) as s:  # another tenant sees none of it
        assert sources.all_sources(s) == [] and sources.all_rules(s) == []


@pytest.mark.usefixtures("database")
def test_removing_a_source_keeps_its_leads(sessions, ctx):
    web = FakeWeb({FEED_URL: (200, {}, feed(item("Kept", "https://news.example.org/kept", FRESH)))})
    with tenant_session(sessions, ctx) as s:
        src = sources.add(s, FEED_URL)
    scout.run_source(sessions, ctx, src.id, web.fetcher(), now=NOW)
    with tenant_session(sessions, ctx) as s:
        assert sources.remove(s, src.id) is True
    with tenant_session(sessions, ctx) as s:
        lead = s.scalars(select(Lead)).one()
    assert lead.title == "Kept" and lead.source_id is None


@pytest.mark.usefixtures("database")
@pytest.mark.parametrize(
    "domain,ok",
    [
        ("example.org", True),
        ("news.example.co.uk", True),
        ("my-site.example", True),
        ("Example.org", False),
        ("no-dot", False),
        ("-bad.example", False),
        ("a..b", False),
        ("x.example\\", False),
    ],
)
def test_database_checks_outlet_domains(sessions, ctx, domain, ok):
    """The domain rule is also enforced by the database, independent of sources.normalize_domain."""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    stmt = text("INSERT INTO outlet_rules (tenant_id, domain, rule, updated_by) VALUES (:t, :d, 'block', 'cli:test')")
    if ok:
        with tenant_session(sessions, ctx) as s:
            s.execute(stmt, {"t": ctx.tenant_id, "d": domain})
    else:
        with pytest.raises(IntegrityError, match="ck_outlet_rules_domain_format"), tenant_session(sessions, ctx) as s:
            s.execute(stmt, {"t": ctx.tenant_id, "d": domain})
