# SPDX-License-Identifier: AGPL-3.0-only
"""The worker, end to end: a fake feed, web, search provider and model, through the real pipeline steps."""

from __future__ import annotations

import dataclasses
import datetime as dt
import email.utils
import json
import threading

import pytest
from sqlalchemy import select, text

from newspilot import hooks, leads, sources, worker
from newspilot.db import Article, Lead, TenantSchedule
from newspilot.search import SearchResult
from newspilot.tenancy import TenantContext, tenant_session
from tests.fakes import FakeWeb

FEED = "https://news.example.org/feed.xml"
STORY = "https://news.example.org/council-budget"
TOPIC = "council budget riverside housing"


def _feed():
    when = email.utils.format_datetime(dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>N</title><item><title>Council approves '
        f"riverside housing budget</title><link>{STORY}</link><pubDate>{when}</pubDate></item></channel></rss>"
    )


def _page():
    paras = "".join(f"<p>{TOPIC} " + " ".join(f"fact{i}x{j}" for j in range(40)) + "</p>" for i in range(9))
    return f'<html><head><meta property="og:site_name" content="News"></head><body>{paras}</body></html>'


class FakeSearch:
    name = "fake"

    def __init__(self, n_words=200):
        self.n_words = n_words

    def news(self, session, query, *, days, limit, lead_id=None):
        body = TOPIC + " " + " ".join(f"other{i}" for i in range(self.n_words))
        return [SearchResult("https://other.example/report", "Council approves riverside housing budget", body, None)]

    def contents(self, session, url, *, lead_id=None):
        return None


class FakeLLM:
    """Answers each pipeline step; a step can be made to fail."""

    def __init__(self, fail=()):
        self.fail, self.calls = set(fail), []

    def complete(self, session, stage, messages, **kw):
        self.calls.append(stage)
        if stage in self.fail:
            raise RuntimeError(f"{stage} unavailable")
        if stage == "score":
            reply = {"items": [{"n": 1, "interest": 3, "news": 3, "reader": 3, "reason": "big local story"}]}
        elif stage in ("draft", "rewrite"):
            reply = (
                f'<h2>What happened</h2><p>The council approved it, <a href="{STORY}">News reported</a>.</p>'
                + "".join("<p>" + " ".join(f"w{i}x{j}" for j in range(60)) + "</p>" for i in range(8))
            )
        else:  # review
            reply = {
                "claims": [],
                "scores": dict.fromkeys(("accuracy", "value", "clarity", "attribution"), 4),
                "issues": [],
                "gain": 3,
                "adds": "context",
                "missing": "",
            }
        return type(
            "Reply", (), {"text": reply if isinstance(reply, str) else json.dumps(reply), "key_source": "platform"}
        )()


@pytest.fixture
def site(sessions, two_tenants):
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    with tenant_session(sessions, ctx) as s:
        sources.add(s, FEED)
    return ctx


def deps(llm=None, search=None, web=None):
    web = web or FakeWeb({FEED: (200, {}, _feed()), STORY: (200, {}, _page())})
    return worker.Deps(llm=llm or FakeLLM(), fetcher=web.fetcher(), search=search or FakeSearch())


def _lead(sessions, ctx):
    with tenant_session(sessions, ctx) as s:
        return s.scalars(select(Lead)).one()


def _approve(sessions, ctx, lead_id):
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:editor")) as s:
        leads.approve(s, lead_id)


def _make_due(sessions, ctx):
    with tenant_session(sessions, ctx) as s:
        s.execute(text("UPDATE leads SET next_attempt_at = now() - interval '1 minute'"))


@pytest.mark.usefixtures("database")
def test_from_feed_to_an_editors_queue(sessions, site):
    d = deps()
    first = worker.run_site(sessions, site.tenant_id, d)
    assert first.done["new_leads"] == 1 and first.done["shortlisted"] == 1 and not first.errors
    lead = _lead(sessions, site)
    assert lead.status == "shortlisted"

    _approve(sessions, site, lead.id)  # the editor's Slack button
    second = worker.run_site(sessions, site.tenant_id, d)
    assert second.done == {"researched": 1, "draft_drafted": 1, "check_passed": 1}, second.errors
    with tenant_session(sessions, site) as s:
        art = s.scalars(select(Article)).one()
        sched = s.get(TenantSchedule, site.tenant_id)
    assert art.status == "in_review" and _lead(sessions, site).status == "drafted"
    assert sched.locked_by is None and "check_passed 1" in sched.last_run_note

    third = worker.run_site(sessions, site.tenant_id, d)  # nothing due: scouted minutes ago, nothing new
    assert third.done == {} and "scout" not in d.llm.calls[-1:]


@pytest.mark.usefixtures("database")
def test_a_site_is_worked_on_by_one_worker_at_a_time(sessions, site):
    assert worker.claim(sessions, site, "worker-a")
    assert not worker.claim(sessions, site, "worker-b")
    assert worker.run_site(sessions, site.tenant_id, deps(), who="worker-b").claimed is False
    with tenant_session(sessions, site) as s:  # worker-a crashed; its lease runs out
        s.execute(text("UPDATE tenant_schedule SET lease_until = now() - interval '1 minute'"))
    assert worker.claim(sessions, site, "worker-b")


@pytest.mark.usefixtures("database")
def test_waiting_for_coverage_is_retried_then_expires(sessions, site):
    d = deps(search=FakeSearch(n_words=40))  # too little independent coverage
    worker.run_site(sessions, site.tenant_id, d)
    lead = _lead(sessions, site)
    _approve(sessions, site, lead.id)
    worker.run_site(sessions, site.tenant_id, d)
    lead = _lead(sessions, site)
    assert (lead.research_status, lead.attempts, lead.status) == ("waiting", 1, "approved")
    assert lead.next_attempt_at - dt.datetime.now(dt.UTC) > dt.timedelta(hours=3, minutes=50)
    for _ in range(2):
        _make_due(sessions, site)
        worker.run_site(sessions, site.tenant_id, d)
    lead = _lead(sessions, site)
    assert lead.status == "expired" and lead.attempts == 3 and "expired after 3 tries" in lead.draft_note


@pytest.mark.usefixtures("database")
def test_drafting_failures_are_retried_then_expire(sessions, site):
    d = deps(llm=FakeLLM(fail={"draft"}))
    worker.run_site(sessions, site.tenant_id, d)
    _approve(sessions, site, _lead(sessions, site).id)
    run = worker.run_site(sessions, site.tenant_id, d)
    lead = _lead(sessions, site)
    assert run.done.get("draft_retry") == 1 and lead.attempts == 1 and lead.status == "approved"
    for _ in range(2):
        _make_due(sessions, site)
        worker.run_site(sessions, site.tenant_id, d)
    assert _lead(sessions, site).status == "expired"


@pytest.mark.usefixtures("database")
def test_out_of_credits_pauses_without_counting_a_try(sessions, site):
    class NoCredits:
        def before_draft(self, session, lead_id, *, regenerate):
            raise hooks.DraftRefused("no credits left")

        def after_draft(self, *a, **kw):
            pass

    d = deps()
    worker.run_site(sessions, site.tenant_id, d)
    _approve(sessions, site, _lead(sessions, site).id)
    hooks.set_draft_hooks(NoCredits())
    try:
        run = worker.run_site(sessions, site.tenant_id, d)
    finally:
        hooks.set_draft_hooks(None)
    lead = _lead(sessions, site)
    assert run.done.get("draft_paused") == 1 and lead.attempts == 0 and lead.next_attempt_at is not None


@pytest.mark.usefixtures("database")
def test_review_outage_is_retried_later_not_every_minute(sessions, site, monkeypatch):
    d = deps(llm=FakeLLM(fail={"review"}))
    worker.run_site(sessions, site.tenant_id, d)
    _approve(sessions, site, _lead(sessions, site).id)
    worker.run_site(sessions, site.tenant_id, d)
    assert d.llm.calls.count("review") == 1
    worker.run_site(sessions, site.tenant_id, d)  # within the hour: not retried
    assert d.llm.calls.count("review") == 1
    monkeypatch.setattr(worker, "FAILURE_RETRY_HOURS", 0)
    worker.run_site(sessions, site.tenant_id, d)
    assert d.llm.calls.count("review") == 2


@pytest.mark.usefixtures("database")
def test_scoring_outage_is_not_hammered(sessions, site):
    d = deps(llm=FakeLLM(fail={"score"}))
    worker.run_site(sessions, site.tenant_id, d)  # scouted, scoring failed
    worker.run_site(sessions, site.tenant_id, d)  # a minute later: no new scout, too soon to score again
    assert d.llm.calls.count("score") == 1 and _lead(sessions, site).status == "new"


@pytest.mark.usefixtures("database")
def test_a_failing_step_does_not_stop_the_others(sessions, site):
    class BrokenFetcher:
        def get(self, *a, **kw):
            raise RuntimeError("network on fire")

    with tenant_session(sessions, site) as s:
        lead, _ = leads.get_or_create(s, source_url="https://news.example.org/manual", title="Manual idea")
    run = worker.run_site(
        sessions, site.tenant_id, worker.Deps(llm=FakeLLM(), fetcher=BrokenFetcher(), search=FakeSearch())
    )
    assert run.errors and run.done.get("scored") == 1  # scouting failed; scoring still ran


@pytest.mark.usefixtures("database")
def test_run_once_covers_every_site_and_run_forever_stops(sessions, two_tenants, site):
    other = TenantContext(two_tenants[1].tenant_id, actor="system:setup")
    with tenant_session(sessions, other) as s:
        sources.add(s, FEED)
    runs = worker.run_once(sessions, deps())
    assert {site.tenant_id, other.tenant_id} <= {r.tenant_id for r in runs}
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    worker.run_forever(sessions, deps(), tick_seconds=0.05, stop=stop)  # returns once stopped
    assert stop.is_set()
