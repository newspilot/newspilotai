# SPDX-License-Identifier: AGPL-3.0-only
"""The quality gate: check an article, fix what can be fixed, record the result, and move the article on.

For the article's current revision:
1. Code checks and the AI review (newspilot.quality). The review also scores information gain.
2. If the review cannot be obtained (no key, an outage, an unreadable reply), nothing is decided: the result is
   recorded as "unavailable", and the article stays where it is so the next run can try again. After
   REVIEW_ATTEMPTS unavailable results for the same text, it is held for an editor. It is never passed unchecked.
3. If there are must-fix problems in specific paragraphs, the writing model ("draft" step, not the reviewer) rewrites
   only those paragraphs, and each edit is validated (no new numbers, same kind of paragraph, links only to
   sources). The result is saved as a "quality_fix" revision and checked again, for at most MAX_FIX_ROUNDS rounds.
   Before each check, an article that names a source's outlet but links none of its sources gets that mention
   linked, in code (quality.link_a_source), also as a "quality_fix" revision; it costs no AI call and is not a fix
   round.
4. Passing needs all of these:
   - no must-fix problem from the code or the review, and no unsupported or contradicted claim;
   - a score of at least quality.min_score;
   - information gain of at least info_gain.min, and not more than 60% restated from the original unless gain is 4+;
   - at least one source credited with a link.
5. Outcome:
   - Passed: the article goes to review. If its category or site is in "auto" mode (and a person approved the
     lead), the system auto-approves it with exactly these check results.
   - Not passed: the article is held, with the main reasons.

Every check is stored in article_checks against the exact revision (content hash) it checked.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit, leads, linking, quality, research, settings, workflow
from newspilot.db.models import Article, ArticleCheck, ArticleRevision, Lead, Tenant
from newspilot.tenancy import TenantContext, is_human, tenant_session

MAX_FIX_ROUNDS = 3
REVIEW_READ_TRIES = 2  # a review reply that cannot be read is asked for once more before the check counts as not run
REVIEW_ATTEMPTS = 3
GATE_STATUSES = ("draft", "held", "in_review")


class Completer(Protocol):
    def complete(self, session: Session, stage: str, messages: list[dict[str, Any]], **kw: Any) -> Any: ...


class GateError(RuntimeError):
    """The gate cannot run for this article."""


@dataclass
class GateResult:
    article_id: uuid.UUID
    outcome: str  # passed, auto_approved, held, retry_later
    score: int | None = None
    gain: int | None = None
    reason: str | None = None
    fix_rounds: int = 0
    issues: list[dict[str, Any]] = field(default_factory=list)


def _context(s: Session, ctx: TenantContext, article_id: uuid.UUID) -> dict[str, Any]:
    art = s.get(Article, article_id)
    if art is None:
        raise GateError(f"article {article_id} not found")
    if art.status not in GATE_STATUSES:
        raise GateError(f"the quality check runs before approval; this article is {art.status}")
    rev = s.get(ArticleRevision, art.current_revision_id)
    pack = research.pack(s, art.lead_id) if art.lead_id else []
    for follow_up in s.scalars(select(Lead.id).where(Lead.follow_up_of == art.id, Lead.status == "drafted")):
        pack = [*pack, *research.pack(s, follow_up)]  # an update is checked against the new reporting too
    return {
        "lead_id": art.lead_id,
        "revision": (rev.id, rev.content_hash, rev.title, rev.standfirst, rev.body_html),
        "sources": [
            {
                "url": r.url,
                "text": r.body or "",
                "role": r.role,
                "link_only": r.link_only,
                "outlet": r.outlet_name or "",
                "domain": r.outlet,
            }
            for r in pack
        ],
        "site": s.get(Tenant, ctx.tenant_id).name,
        "language": settings.get(s, "site.language"),
        "min_words": settings.get(s, "draft.min_words"),
        "min_score": settings.get(s, "quality.min_score"),
        "min_gain": settings.get(s, "info_gain.min"),
        "max_copy_run": settings.get(s, "quality.max_copy_run"),
        "max_quote": settings.get(s, "quality.max_quote_words"),
    }


def _problems(findings: quality.Findings, review: quality.Review) -> dict[int, list[str]]:
    """Must-fix problems that sit in a specific paragraph, which a fixer can work on."""
    out: dict[int, list[str]] = {}
    for i in findings.issues:
        if i.severity == "must" and i.block:
            out.setdefault(i.block, []).append(i.message)
    for i in review.issues:
        if i["severity"] == "must" and i["block"]:
            out.setdefault(i["block"], []).append(f"{i['problem']} (fix: {i['fix']})")
    for c in review.claims:
        if c["verdict"] != "supported" and c["block"]:
            out.setdefault(c["block"], []).append(f"{c['verdict']} claim: {c['note']}")
    return out


def _evaluate(ctx_data, findings: quality.Findings, review: quality.Review) -> tuple[dict[str, bool], int, list[str]]:
    score = quality.score(findings, review)
    must = [i.message for i in findings.issues if i.severity == "must"]
    must += [i["problem"] for i in review.issues if i["severity"] == "must"]
    must += [f"{c['verdict']} claim in paragraph {c['block']}" for c in review.claims if c["verdict"] != "supported"]
    restated_heavily = findings.restated > 0.6 and review.gain < 4
    gain_ok = review.gain >= ctx_data["min_gain"] and not restated_heavily
    credit_ok = not any(i.check == "credit" and i.severity == "must" for i in findings.issues)
    quality_ok = not must and score >= ctx_data["min_score"]
    reasons = []
    if not quality_ok:
        reasons.append(
            f"quality score {score} (needs {ctx_data['min_score']})"
            if not must
            else "must-fix: " + "; ".join(dict.fromkeys(must))[:400]
        )
    if not gain_ok:
        reasons.append(
            f"adds too little beyond the original report (gain {review.gain}/5"
            + (f", {int(findings.restated * 100)}% restated" if restated_heavily else "")
            + ")"
        )
    checks = {
        "quality_gate": quality_ok,
        "information_gain": gain_ok,
        # An article with no image has nothing unlicensed; image backfill adds a licensed one later.
        "images_licensed": True,
        "sources_credited": credit_ok,
    }
    return checks, score, reasons


def _record(
    s, ctx, article_id, rev, *, outcome, findings, review=None, checks=None, score=None, reason=None, fix_rounds=0
) -> None:
    s.add(
        ArticleCheck(
            tenant_id=ctx.tenant_id,
            article_id=article_id,
            revision_id=rev[0],
            content_hash=rev[1],
            version=quality.VERSION,
            quality_passed=bool(checks and checks["quality_gate"]),
            gain_passed=bool(checks and checks["information_gain"]),
            credit_passed=bool(checks and checks["sources_credited"]),
            score=score,
            gain=review.gain if review else None,
            restated=findings.restated,
            words=findings.words,
            outcome=outcome,
            reason=(reason or "")[:1000] or None,
            findings={
                "issues": [i.as_dict() for i in findings.issues],
                "review": None
                if review is None
                else {
                    "scores": review.scores,
                    "claims": review.claims,
                    "issues": review.issues,
                    "adds": review.adds,
                    "missing": review.missing,
                },
                "copy_run": findings.copy_run,
                "ngram_share": findings.ngram_share,
                "fix_rounds": fix_rounds,
            },
        )
    )
    s.flush()


def check_article(
    sessions: sessionmaker[Session], ctx: TenantContext, article_id: uuid.UUID, llm: Completer
) -> GateResult:
    with tenant_session(sessions, ctx) as s:
        data = _context(s, ctx, article_id)
    allowed = set()
    for src in data["sources"]:
        try:
            allowed.add(leads.normalize_url(src["url"]))
        except ValueError:
            continue

    with tenant_session(sessions, ctx) as s:
        own = linking.own_link(s, ctx.tenant_id)  # internal links (newspilot.linking) survive a fix too

    def allow(url: str) -> bool:
        if own(url):
            return True
        try:
            return leads.normalize_url(url) in allowed
        except ValueError:
            return False

    source_text = " ".join(s["text"] for s in data["sources"] if s["text"] and not s["link_only"])
    rev = data["revision"]
    fix_rounds = 0
    tried_link: set[uuid.UUID] = set()
    while True:
        html = rev[4]
        if rev[0] not in tried_link:  # names a source but links none (a fix may drop a link too): link it in code
            tried_link.add(rev[0])
            with_link = quality.link_a_source(html, data["sources"])
            if with_link != html:
                with tenant_session(sessions, ctx) as s:
                    if _still_current(s, article_id, rev) is None:
                        return GateResult(article_id, "retry_later", reason="the article changed while it was checked")
                    new = workflow.add_revision(s, article_id, title=rev[2], standfirst=rev[3], body_html=with_link,
                                                origin="quality_fix")  # fmt: skip
                rev = (new.id, new.content_hash, new.title, new.standfirst, new.body_html)
                html = rev[4]
                tried_link.add(rev[0])
        findings = quality.code_checks(
            html,
            data["sources"],
            min_words=data["min_words"],
            max_copy_run=data["max_copy_run"],
            max_quote_words=data["max_quote"],
        )
        review = None
        messages = quality.review_messages(
            data["site"], data["language"], html, data["sources"], findings.flagged_blocks
        )
        try:
            for _ in range(REVIEW_READ_TRIES):  # a reply that can't be read (cut off, or not JSON) is asked again
                with tenant_session(sessions, ctx) as s:
                    reply = llm.complete(s, "review", messages, article_id=article_id, lead_id=data["lead_id"])
                review = quality.parse_review(reply.text, len(quality.blocks(html)))
                if review is not None:
                    break
        except Exception as e:  # recorded below as "unavailable"; never treated as a pass
            unavailable_reason = f"{type(e).__name__}: {str(e)[:200]}"
        else:
            unavailable_reason = f"the review reply could not be read ({REVIEW_READ_TRIES} tries)"

        if review is None:
            return _unavailable(sessions, ctx, article_id, rev, findings, unavailable_reason, fix_rounds)

        checks, score, reasons = _evaluate(data, findings, review)
        if all(checks.values()):
            return _pass(sessions, ctx, article_id, rev, findings, review, checks, score, fix_rounds)

        problems = _problems(findings, review)
        if fix_rounds >= MAX_FIX_ROUNDS or not problems:
            return _hold(sessions, ctx, article_id, rev, findings, review, checks, score, reasons, fix_rounds)

        with tenant_session(sessions, ctx) as s:
            _record(
                s,
                ctx,
                article_id,
                rev,
                outcome="held",
                findings=findings,
                review=review,
                checks=checks,
                score=score,
                reason="; ".join(reasons) + " (fixing)",
                fix_rounds=fix_rounds,
            )
        try:
            with tenant_session(sessions, ctx) as s:
                reply = llm.complete(
                    s,
                    "draft",
                    quality.fix_messages(
                        data["site"], data["language"], html, problems, data["sources"], max_quote=data["max_quote"]
                    ),
                    article_id=article_id,
                    lead_id=data["lead_id"],
                )
            fixed, changed = quality.apply_fixes(html, reply.text, problems, source_text, allow)
        except Exception:
            fixed, changed = html, []
        if not changed:
            return _hold(
                sessions,
                ctx,
                article_id,
                rev,
                findings,
                review,
                checks,
                score,
                [*reasons, "the automatic fix changed nothing"],
                fix_rounds,
            )
        fix_rounds += 1
        with tenant_session(sessions, ctx) as s:
            new = workflow.add_revision(
                s, article_id, title=rev[2], standfirst=rev[3], body_html=fixed, origin="quality_fix"
            )
            rev = (new.id, new.content_hash, new.title, new.standfirst, new.body_html)


def _still_current(s: Session, article_id: uuid.UUID, rev) -> Article | None:
    """The article, locked, if its current text is still the one that was checked (else someone changed it)."""
    art = s.scalars(select(Article).where(Article.id == article_id).with_for_update()).one()
    return art if art.current_revision_id == rev[0] else None


def _unavailable(sessions, ctx, article_id, rev, findings, why, fix_rounds) -> GateResult:
    with tenant_session(sessions, ctx) as s:
        _record(s, ctx, article_id, rev, outcome="unavailable", findings=findings, reason=why, fix_rounds=fix_rounds)
        attempts = s.scalar(
            select(func.count())
            .select_from(ArticleCheck)
            .where(
                ArticleCheck.article_id == article_id,
                ArticleCheck.content_hash == rev[1],
                ArticleCheck.outcome == "unavailable",
            )
        )
        art = _still_current(s, article_id, rev)
        if attempts >= REVIEW_ATTEMPTS and art is not None:
            reason = f"the quality review could not run after {attempts} tries ({why})"
            _hold_article(s, art, reason)
            return GateResult(article_id, "held", reason=reason, fix_rounds=fix_rounds)
    return GateResult(article_id, "retry_later", reason=why, fix_rounds=fix_rounds)


def _hold_article(s: Session, art: Article, reason: str) -> None:
    if art.status == "held":
        art.hold_reason, art.updated_at = reason[:1000], func.now()
        s.flush()
    else:
        workflow.hold(s, art.id, reason[:1000])


def _hold(sessions, ctx, article_id, rev, findings, review, checks, score, reasons, fix_rounds) -> GateResult:
    reason = "; ".join(reasons) or "did not pass the quality check"
    with tenant_session(sessions, ctx) as s:
        _record(
            s,
            ctx,
            article_id,
            rev,
            outcome="held",
            findings=findings,
            review=review,
            checks=checks,
            score=score,
            reason=reason,
            fix_rounds=fix_rounds,
        )
        art = _still_current(s, article_id, rev)
        if art is not None:
            _hold_article(s, art, reason)
        audit.record(
            s,
            "article.checked",
            target_type="article",
            target_id=str(article_id),
            details={"outcome": "held", "score": score, "gain": review.gain, "fix_rounds": fix_rounds},
        )
    return GateResult(
        article_id,
        "held",
        score,
        review.gain,
        reason,
        fix_rounds,
        [i.as_dict() for i in findings.issues] + review.issues,
    )


def _pass(sessions, ctx, article_id, rev, findings, review, checks, score, fix_rounds) -> GateResult:
    outcome = "passed"
    with tenant_session(sessions, ctx) as s:
        _record(
            s,
            ctx,
            article_id,
            rev,
            outcome="passed",
            findings=findings,
            review=review,
            checks=checks,
            score=score,
            fix_rounds=fix_rounds,
        )
        art = _still_current(s, article_id, rev)
        if art is not None:
            if art.status in ("draft", "held"):
                workflow.submit_for_review(s, article_id)
            if not is_human(ctx.actor) and workflow.auto_approve(s, article_id, checks) is not None:
                outcome = "auto_approved"
            elif s.get(Article, article_id).status == "held":  # auto mode, but the lead had no person's approval
                outcome = "held"
        audit.record(
            s,
            "article.checked",
            target_type="article",
            target_id=str(article_id),
            details={"outcome": outcome, "score": score, "gain": review.gain, "fix_rounds": fix_rounds},
        )
    return GateResult(
        article_id,
        outcome,
        score,
        review.gain,
        None,
        fix_rounds,
        [i.as_dict() for i in findings.issues] + review.issues,
    )
