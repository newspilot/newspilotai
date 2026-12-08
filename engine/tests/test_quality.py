# SPDX-License-Identifier: AGPL-3.0-only
"""Quality checks, the fixer and the gate. The model is faked."""

from __future__ import annotations

import dataclasses
import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from newspilot import gate, leads, publish_mode, quality, workflow
from newspilot.db import Approval, Article, ArticleCheck, ArticleRevision, ResearchSource
from newspilot.gate import GateError
from newspilot.tenancy import tenant_session

ORIGINAL = "https://original.example/story"
OTHER = "https://other.example/report"
SOURCE_TEXT = (
    "The council voted 7 to 2 on Monday to approve a budget of 4,500,000 for riverside housing. "
    "Construction starts in March and the plan includes 120 new homes near the old docks. "
) * 3


def para(n, extra=""):
    return f"<p>{' '.join(f'point{n}x{i}' for i in range(60))} {extra}</p>"


def good_article(link=ORIGINAL):
    return (
        f'<h2>What happened</h2><p>The council approved the plan, <a href="{link}">the Original reported</a>, '
        "with 120 homes planned.</p>" + "".join(para(i) for i in range(8))
    )


SOURCES = [
    {"url": ORIGINAL, "text": SOURCE_TEXT, "role": "original", "link_only": False},
    {"url": OTHER, "text": "Other outlet text about the plan " * 30, "role": "related", "link_only": False},
]


# ── code checks (no database) ───────────────────────────────────────────────────────────────────────────────────


def test_a_good_article_has_no_must_fix_findings():
    f = quality.code_checks(good_article(), SOURCES, min_words=400)
    assert [i.check for i in f.issues if i.severity == "must"] == []
    assert f.linked_sources == 1 and f.words > 400


def test_unmatched_numbers_flag_their_paragraph():
    html = good_article() + "<p>The budget is 9,999,000 and 77 homes.</p>"
    f = quality.code_checks(html, SOURCES, min_words=10)
    last = len(quality.blocks(html))
    assert f.flagged_blocks == [last]


def test_copying_is_caught_per_paragraph_but_quotes_are_exempt():
    copied = "<p>" + SOURCE_TEXT[:400] + "</p>"
    f = quality.code_checks(good_article() + copied, SOURCES, min_words=10)
    copying = [i for i in f.issues if i.check == "copying"]
    assert copying and copying[0].block == len(quality.blocks(good_article() + copied))
    quoted = '<p>The mayor said: "' + " ".join(SOURCE_TEXT.split()[:28]) + '"</p>'
    f = quality.code_checks(good_article() + quoted, SOURCES, min_words=10, max_quote_words=30)
    assert not [i for i in f.issues if i.check == "copying" and i.block]
    assert not [i for i in f.issues if i.check == "quotes"]


def test_long_quotes_short_articles_and_missing_credit():
    long_quote = '<p>She said "' + " ".join(f"w{i}" for i in range(35)) + '" at the meeting.</p>'
    f = quality.code_checks(
        good_article(link="https://elsewhere.example/x") + long_quote, SOURCES, min_words=10, max_quote_words=30
    )
    checks = {(i.check, i.severity) for i in f.issues}
    assert ("quotes", "must") in checks and ("credit", "must") in checks
    short = quality.code_checks("<p>Too short.</p>", SOURCES, min_words=400)
    assert ("length", "must") in {(i.check, i.severity) for i in short.issues}


def test_restated_share():
    assert quality.restated_share(SOURCE_TEXT, SOURCE_TEXT) == 1.0
    assert quality.restated_share("Something entirely different happened today in the hills.", SOURCE_TEXT) == 0.0


def test_review_parsing_is_strict():
    good = {
        "claims": [{"block": 2, "verdict": "Unsupported", "note": "n"}, {"block": 99, "verdict": "supported"}],
        "scores": {"accuracy": 9, "value": 0, "clarity": 3, "attribution": 4},
        "issues": [{"block": 2, "severity": "must", "problem": "p", "fix": "f"}],
        "gain": 7,
    }
    r = quality.parse_review("```json\n" + json.dumps(good) + "\n```", 5)
    assert r.scores == {"accuracy": 5, "value": 1, "clarity": 3, "attribution": 4} and r.gain == 5
    assert r.claims[0]["verdict"] == "unsupported" and r.claims[1]["block"] is None
    assert quality.parse_review("no json", 5) is None
    assert quality.parse_review(json.dumps({"scores": {"accuracy": 3}}), 5) is None  # missing parts: unusable


def test_fixes_are_validated():
    html = "<p>Old one 120 homes.</p><p>Old two.</p><ul><li>Item.</li></ul>"
    problems = {1: ["x"], 3: ["y"]}
    reply = json.dumps(
        {
            "edits": [
                {"block": 1, "html": f'<p>New one with 120 homes, <a href="{ORIGINAL}">source</a>.</p>'},
                {"block": 2, "html": "<p>Not flagged, must be ignored.</p>"},
                {"block": 3, "html": "<p>Wrong kind of block.</p>"},
            ]
        }
    )
    out, changed = quality.apply_fixes(html, reply, problems, SOURCE_TEXT, lambda u: u == ORIGINAL)
    assert changed == [1] and "Not flagged" not in out and "<li>Item.</li>" in out
    invented = json.dumps({"edits": [{"block": 1, "html": "<p>Now 98765 homes.</p>"}]})
    assert quality.apply_fixes(html, invented, problems, SOURCE_TEXT, lambda u: True)[1] == []
    fake_link = json.dumps({"edits": [{"block": 1, "html": '<p>See <a href="https://made-up.example/">this</a>.</p>'}]})
    out, _ = quality.apply_fixes(html, fake_link, problems, SOURCE_TEXT, lambda u: u == ORIGINAL)
    assert "made-up.example" not in out


def test_notes_about_the_sources_are_told_from_reporting():
    leaked = [
        "The sources do not specify the NOC status of Amir or Ghafari.",
        "The available sources don't say when he returns.",
        "His age is not given in the sources.",
        "Editor's note: check the score.",
        "According to the provided material, the plan was approved.",
    ]
    news = [
        "Sources close to the board did not comment.",
        "Reports differ on whether the decisions are final.",
        "The sources said he will not play.",
        "The Herald reported that the council would not meet.",
    ]
    assert all(quality.notes(t) for t in leaked) and not any(quality.notes(t) for t in news)


def test_a_note_in_the_article_is_a_must_fix_problem_in_its_paragraph():
    html = good_article() + "<p>The plan was approved. The sources do not specify the cost of the land.</p>"
    f = quality.code_checks(html, SOURCES, min_words=10)
    notes = [i for i in f.issues if i.check == "notes"]
    assert len(notes) == 1 and notes[0].severity == "must" and notes[0].block == len(quality.blocks(html))


def test_a_fix_that_writes_a_note_is_rejected_and_an_empty_paragraph_is_removed():
    html = (
        "<p>The council met on Monday and backed it.</p><h2>Next</h2><p>Unsupported claim here.</p><ul><li>A.</li></ul>"
    )
    problems = {1: ["x"], 2: ["y"], 3: ["z"], 4: ["w"]}
    note = json.dumps({"edits": [{"block": 1, "html": "<p>The sources do not specify when the council met.</p>"}]})
    assert quality.apply_fixes(html, note, problems, SOURCE_TEXT, lambda u: True)[1] == []
    removed = json.dumps({"edits": [{"block": 3, "html": ""}, {"block": 2, "html": ""}, {"block": 4, "html": ""}]})
    out, changed = quality.apply_fixes(html, removed, problems, SOURCE_TEXT, lambda u: True)
    assert changed == [3] and "Unsupported claim" not in out  # a paragraph only: never a heading or a list item
    assert out == "<p>The council met on Monday and backed it.</p><h2>Next</h2><ul><li>A.</li></ul>"


def test_the_fix_prompt_asks_for_reader_copy():
    prompt = quality.fix_messages("Site", "English", "<p>x</p>", {1: ["y"]}, SOURCES, max_quote=30)[0]["content"]
    assert "Never write about the sources" in prompt and 'return "" as its html' in prompt


# ── the gate against the database ───────────────────────────────────────────────────────────────────────────────


class FakeLLM:
    def __init__(self, **replies):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.calls: list[str] = []

    def complete(self, session, stage, messages, **kw):
        self.calls.append(stage)
        reply = self.replies[stage].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return type(
            "Reply", (), {"text": reply if isinstance(reply, str) else json.dumps(reply), "key_source": "platform"}
        )()


def review(gain=3, scores=4, issues=(), claims=()):
    return {
        "claims": list(claims),
        "scores": dict.fromkeys(("accuracy", "value", "clarity", "attribution"), scores),
        "issues": list(issues),
        "gain": gain,
        "adds": "context",
        "missing": "",
    }


@pytest.fixture
def ctx(two_tenants):
    return dataclasses.replace(two_tenants[0], actor="system:pipeline")


def _article(sessions, ctx, html=None, *, lead_approved=True):
    with tenant_session(sessions, ctx) as s:
        lead, _ = leads.get_or_create(s, source_url=ORIGINAL, title="Council approves budget")
        for url, role, body_text in ((ORIGINAL, "original", SOURCE_TEXT), (OTHER, "related", SOURCES[1]["text"])):
            s.add(
                ResearchSource(
                    tenant_id=ctx.tenant_id,
                    lead_id=lead.id,
                    url=url,
                    url_hash=leads.source_hash(url),
                    outlet=url.split("/")[2],
                    role=role,
                    body=body_text,
                    words=len(body_text.split()),
                    fetched_via="direct",
                )
            )
        lead.research_status = "ready"
    if lead_approved:
        with tenant_session(sessions, dataclasses.replace(ctx, actor="user:editor")) as s:
            leads.approve(s, lead.id)
    with tenant_session(sessions, ctx) as s:
        art = workflow.create_article(
            s, title="Council approves budget", body_html=html or good_article(), lead_id=lead.id
        )
    return art.id


def _state(sessions, ctx, article_id):
    with tenant_session(sessions, ctx) as s:
        art = s.get(Article, article_id)
        checks = list(
            s.scalars(
                select(ArticleCheck).where(ArticleCheck.article_id == article_id).order_by(ArticleCheck.checked_at)
            )
        )
        revs = list(
            s.scalars(
                select(ArticleRevision).where(ArticleRevision.article_id == article_id).order_by(ArticleRevision.number)
            )
        )
        approvals = list(s.scalars(select(Approval).where(Approval.article_id == article_id)))
    return art, checks, revs, approvals


@pytest.mark.usefixtures("database")
def test_passing_article_goes_to_an_editor_in_human_mode(sessions, ctx):
    article_id = _article(sessions, ctx)
    result = gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review()]))
    art, checks, revs, approvals = _state(sessions, ctx, article_id)
    assert result.outcome == "passed" and art.status == "in_review" and approvals == []
    assert checks[-1].outcome == "passed" and checks[-1].content_hash == revs[-1].content_hash
    assert checks[-1].score >= 60 and checks[-1].gain == 3


@pytest.mark.usefixtures("database")
def test_passing_article_is_auto_approved_in_auto_mode(sessions, ctx):
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:owner")) as s:
        publish_mode.set_site_mode(s, "auto")
    article_id = _article(sessions, ctx)
    result = gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review()]))
    art, _, _, approvals = _state(sessions, ctx, article_id)
    assert result.outcome == "auto_approved" and art.status == "approved"
    assert [a.decision for a in approvals] == ["auto_approved"]
    assert approvals[0].checklist == {
        "quality_gate": True,
        "information_gain": True,
        "images_licensed": True,
        "sources_credited": True,
    }


@pytest.mark.usefixtures("database")
def test_auto_mode_without_a_persons_lead_approval_is_held(sessions, ctx):
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:owner")) as s:
        publish_mode.set_site_mode(s, "auto")
    article_id = _article(sessions, ctx, lead_approved=False)
    result = gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review()]))
    assert result.outcome == "held" and _state(sessions, ctx, article_id)[0].status == "held"


@pytest.mark.usefixtures("database")
def test_must_fix_problem_is_fixed_and_rechecked(sessions, ctx):
    bad = good_article() + "<p>The budget is 9,999,000.</p>"
    article_id = _article(sessions, ctx, bad)
    last = len(quality.blocks(bad))
    llm = FakeLLM(
        review=[
            review(claims=[{"block": last, "verdict": "contradicted", "note": "the budget was 4,500,000"}]),
            review(),
        ],
        draft=[{"edits": [{"block": last, "html": "<p>The budget is 4,500,000.</p>"}]}],
    )
    result = gate.check_article(sessions, ctx, article_id, llm)
    art, checks, revs, _ = _state(sessions, ctx, article_id)
    assert result.outcome == "passed" and result.fix_rounds == 1 and llm.calls == ["review", "draft", "review"]
    assert revs[-1].origin == "quality_fix" and "4,500,000" in revs[-1].body_html
    assert [c.outcome for c in checks] == ["held", "passed"] and art.status == "in_review"


@pytest.mark.usefixtures("database")
def test_a_note_left_in_a_draft_is_fixed_before_it_passes(sessions, ctx):
    leaked = good_article() + "<p>The homes are near the docks. The sources do not specify the builder.</p>"
    article_id = _article(sessions, ctx, leaked)
    last = len(quality.blocks(leaked))
    llm = FakeLLM(review=[review(), review()],  # the review missed it: the code check holds it
                  draft=[{"edits": [{"block": last, "html": "<p>The homes are near the docks.</p>"}]}])  # fmt: skip
    result = gate.check_article(sessions, ctx, article_id, llm)
    art, checks, revs, _ = _state(sessions, ctx, article_id)
    assert result.outcome == "passed" and result.fix_rounds == 1 and "do not specify" not in revs[-1].body_html
    assert "not for readers" in checks[0].reason and checks[0].outcome == "held"


@pytest.mark.usefixtures("database")
def test_still_failing_after_three_fix_rounds_is_held(sessions, ctx):
    bad = good_article() + "<p>The budget is 9,999,000.</p>"
    article_id = _article(sessions, ctx, bad)
    last = len(quality.blocks(bad))
    claim = {"block": last, "verdict": "unsupported", "note": "not in sources"}
    llm = FakeLLM(
        review=[review(claims=[claim])] * 4,
        draft=[
            {"edits": [{"block": last, "html": "<p>The budget is 4,500,000 now.</p>"}]},
            {"edits": [{"block": last, "html": "<p>The budget is 4,500,000 in total.</p>"}]},
            {"edits": [{"block": last, "html": "<p>The budget is 4,500,000 overall.</p>"}]},
        ],
    )
    result = gate.check_article(sessions, ctx, article_id, llm)
    art, _, revs, _ = _state(sessions, ctx, article_id)
    assert result.outcome == "held" and result.fix_rounds == gate.MAX_FIX_ROUNDS == 3 and art.status == "held"
    assert "unsupported claim" in art.hold_reason and [r.origin for r in revs][-3:] == ["quality_fix"] * 3


@pytest.mark.usefixtures("database")
def test_low_information_gain_is_held_without_a_fix(sessions, ctx):
    article_id = _article(sessions, ctx)
    llm = FakeLLM(review=[review(gain=1)])
    result = gate.check_article(sessions, ctx, article_id, llm)
    art, *_ = _state(sessions, ctx, article_id)
    assert result.outcome == "held" and "adds too little" in art.hold_reason and llm.calls == ["review"]


@pytest.mark.usefixtures("database")
def test_low_score_is_held(sessions, ctx):
    article_id = _article(sessions, ctx)
    result = gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review(scores=2)]))
    assert result.outcome == "held" and "quality score" in result.reason


@pytest.mark.usefixtures("database")
def test_review_unavailable_is_retried_then_held(sessions, ctx):
    article_id = _article(sessions, ctx)
    for attempt, expected in ((1, "retry_later"), (2, "retry_later"), (3, "held")):
        llm = FakeLLM(review=[RuntimeError("provider down")] if attempt != 2 else ["not json", '{"cut off": '])
        assert gate.check_article(sessions, ctx, article_id, llm).outcome == expected
        art, checks, *_ = _state(sessions, ctx, article_id)
        assert art.status == ("held" if expected == "held" else "draft")
    assert [c.outcome for c in checks] == ["unavailable"] * 3 and "could not run after 3 tries" in art.hold_reason
    assert "could not be read (2 tries)" in checks[1].reason


@pytest.mark.usefixtures("database")
def test_a_review_reply_that_cannot_be_read_is_asked_for_again(sessions, ctx):
    article_id = _article(sessions, ctx)
    llm = FakeLLM(review=['{"claims": [], "scores": {"accuracy": 4', review()])  # cut off at the token limit
    assert gate.check_article(sessions, ctx, article_id, llm).outcome == "passed" and llm.calls == ["review"] * 2


@pytest.mark.usefixtures("database")
def test_a_held_article_can_be_checked_again(sessions, ctx):
    article_id = _article(sessions, ctx)
    gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review(gain=0)]))
    assert _state(sessions, ctx, article_id)[0].status == "held"
    assert gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review()])).outcome == "passed"
    assert _state(sessions, ctx, article_id)[0].status == "in_review"


@pytest.mark.usefixtures("database")
def test_only_unapproved_articles_are_checked_and_results_are_permanent(sessions, ctx):
    article_id = _article(sessions, ctx)
    gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review()]))
    editor = dataclasses.replace(ctx, actor="user:editor")
    with tenant_session(sessions, editor) as s:
        art = s.get(Article, article_id)
        workflow.approve(s, article_id, art.current_revision_id, dict.fromkeys(workflow.REQUIRED_CHECKLIST, True))
    with pytest.raises(GateError, match="before approval"):
        gate.check_article(sessions, ctx, article_id, FakeLLM())
    with pytest.raises(ProgrammingError, match="permission denied"), tenant_session(sessions, ctx) as s:
        s.execute(text("UPDATE article_checks SET outcome = 'passed'"))


# ── linking a source the article names ─────────────────────────────────────────────────────────────────────────

NAMED = [
    {"url": "https://www.ledger.co.uk/news/articles/abc", "outlet": "Ledger News", "domain": "www.ledger.co.uk"},
    {"url": "https://www.theherald.com/news/x?utm_source=feed", "outlet": "", "domain": "www.theherald.com"},
]


def test_outlet_names_come_from_the_name_and_the_domain():
    assert quality.outlet_names(NAMED[0]) == ["Ledger News", "ledger"]
    assert quality.outlet_names(NAMED[1]) == ["theherald", "herald"]
    gazette = {"outlet": "The Gazette", "domain": "www.thegazette.com"}
    assert quality.outlet_names(gazette) == ["The Gazette", "thegazette", "Gazette"]


def test_the_first_mention_of_a_source_becomes_its_link():
    html = ("<h2>What the Ledger said</h2><p>Selectors met on Monday.</p>"
            "<p>The Herald reported concerns. The Ledger says the board will decide.</p>")  # fmt: skip
    out = quality.link_a_source(html, NAMED)
    # the original (listed first) wins; headings are never linked; only one link is added
    assert out == ("<h2>What the Ledger said</h2><p>Selectors met on Monday.</p><p>The Herald reported concerns. "
                   'The <a href="https://www.ledger.co.uk/news/articles/abc">Ledger</a> says the board will '
                   "decide.</p>")  # fmt: skip
    assert quality.code_checks(out + para(1), NAMED, min_words=1, max_copy_run=30, max_quote_words=30).linked_sources


def test_a_second_source_is_linked_when_the_first_is_not_named():
    out = quality.link_a_source("<p>As the Herald reported, the plan stalled.</p>", NAMED)
    assert '<a href="https://www.theherald.com/news/x?utm_source=feed">Herald</a> reported' in out


def test_an_article_already_crediting_a_source_or_naming_none_is_unchanged():
    linked = '<p>The <a href="https://www.theherald.com/news/x">Herald</a> and the Ledger reported it.</p>'
    assert quality.link_a_source(linked, NAMED) == linked  # the same page without tracking counts as linked
    unnamed = "<p>Selectors met on Monday and named the squad.</p>"
    assert quality.link_a_source(unnamed, NAMED) == unnamed
    inside = '<p>Read <a href="https://example.org/">the Ledger story</a> on another site.</p>'
    assert quality.link_a_source(inside, NAMED) == inside  # never a link inside a link


@pytest.mark.usefixtures("database")
def test_a_draft_naming_its_source_without_a_link_is_linked_in_code_and_passes(sessions, ctx):
    unlinked = "<h2>What happened</h2><p>The council approved the plan, the Original reported.</p>"
    article_id = _article(sessions, ctx, unlinked + "".join(para(i) for i in range(8)))
    llm = FakeLLM(review=[review()])
    result = gate.check_article(sessions, ctx, article_id, llm)
    art, checks, revs, _ = _state(sessions, ctx, article_id)
    assert result.outcome == "passed" and result.fix_rounds == 0 and llm.calls == ["review"]  # no AI call to link
    assert revs[-1].origin == "quality_fix" and f'the <a href="{ORIGINAL}">Original</a> reported' in revs[-1].body_html
    assert len(checks) == 1 and checks[0].content_hash == revs[-1].content_hash and art.status == "in_review"


@pytest.mark.usefixtures("database")
def test_a_draft_naming_no_source_is_still_held_for_credit(sessions, ctx):
    article_id = _article(sessions, ctx, "<p>The council approved the plan.</p>" + "".join(para(i) for i in range(8)))
    result = gate.check_article(sessions, ctx, article_id, FakeLLM(review=[review()]))
    art, _, revs, _ = _state(sessions, ctx, article_id)
    assert result.outcome == "held" and "links none of its sources" in art.hold_reason and len(revs) == 1
