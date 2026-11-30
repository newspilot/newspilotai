# SPDX-License-Identifier: AGPL-3.0-only
"""The admin panel's pages, as Starlette routes under /admin (added to `newspilot serve` by newspilot.web).

Editors can see the status, decide story ideas, manage sources and choose authors. Admins can also change settings,
publishing modes, connections, AI keys and models, and people. Pages are plain HTML forms: no scripts at all.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import uuid
from collections.abc import Callable
from urllib.parse import parse_qs, quote, urlsplit

from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from newspilot import categories, directus, leads, publish_mode, settings, slack, sources
from newspilot.admin import auth
from newspilot.db.models import (
    Article,
    Author,
    Category,
    Lead,
    PanelUser,
    Tenant,
    TenantSchedule,
    TenantSecret,
)
from newspilot.llm.keys import secret_name
from newspilot.llm.stages import MODEL_ID, STAGES
from newspilot.secret_store import LocalKeyProvider, SecretStore
from newspilot.settings_registry import InvalidSettingError, definition
from newspilot.tenancy import TenantContext, tenant_for_domain, tenant_id_for_slug, tenant_session

LOG = logging.getLogger("newspilot.admin")
COOKIE = "np_admin"
MAX_FORM_BYTES = 256 * 1024
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}
# The settings page, in the order the site owner chose. Directus and Slack are on Connections; models on AI.
SECTIONS = [
    ("Site", ["site.language", "site.audience"]),
    ("Website", ["website.logo", "website.accent", "website.footer", "indexnow.enabled"]),
    ("Publishing", ["publish.daily_limit", "publish.min_gap_minutes"]),
    ("Story ideas", ["leads.min_score", "slack.post_every_minutes"]),
    ("Quality", ["quality.min_score", "info_gain.min", "quality.max_copy_run", "quality.max_quote_words",
                 "draft.min_words"]),
    ("Links", ["links.internal", "links.max_internal"]),
    ("Running", ["schedule.scout_minutes", "scout.max_age_hours"]),
]  # fmt: skip
ON_OTHER_PAGES = {"directus.url", "slack.channel"}
KEY_PROVIDERS = [("openrouter", "OpenRouter (AI models)"), ("exa", "Exa (research search)")]
NAV = [
    ("/admin", "Status", False), ("/admin/ideas", "Story ideas", False), ("/admin/sources", "Sources", False),
    ("/admin/categories", "Categories and authors", False), ("/admin/settings", "Settings", True),
    ("/admin/connections", "Connections", True), ("/admin/ai", "AI", True), ("/admin/people", "People", True),
]  # fmt: skip

env = Environment(loader=PackageLoader("newspilot.admin", "templates"), autoescape=select_autoescape(["html"]))


class Refused(ValueError):
    """A change the person asked for was refused; the message is shown to them."""


def _store(store) -> SecretStore:
    return store or SecretStore(LocalKeyProvider.from_env())


def create_routes(sessions: sessionmaker[Session], *, store=None, slack_factory=None) -> list[Route]:
    def tenant_for(request: Request) -> uuid.UUID | None:
        host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower().rstrip(".")
        tenant_id = tenant_for_domain(sessions, host) if host else None
        if tenant_id is None and os.environ.get("NEWSPILOT_SITE"):
            tenant_id = tenant_id_for_slug(sessions, os.environ["NEWSPILOT_SITE"].strip())
        return tenant_id

    def render(name: str, request: Request, signed: auth.Signed | None, status: int = 200, **ctx) -> HTMLResponse:
        nav = [(p, label) for p, label, admin_only in NAV if signed and (signed.is_admin or not admin_only)]
        body = env.get_template(name).render(signed=signed, nav=nav, path=request.url.path,
                                             saved=request.query_params.get("saved") == "1", **ctx)  # fmt: skip
        return HTMLResponse(body, status_code=status, headers=HEADERS)

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not origin:
            return True  # some browsers send neither; the CSRF token still has to match
        return (urlsplit(origin).netloc or "").lower() == (request.headers.get("host") or "").lower()

    async def read_form(request: Request) -> dict[str, list[str]] | None:
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return None
        return parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)

    def view(handler: Callable, *, admin: bool = False):
        async def endpoint(request: Request) -> Response:
            tenant_id = await run_in_threadpool(tenant_for, request)
            if tenant_id is None:
                return HTMLResponse("<!doctype html><title>Not set up</title><p>No site uses this address.</p>",
                                    status_code=404, headers=HEADERS)  # fmt: skip
            signed = await run_in_threadpool(auth.signed_in, sessions, tenant_id, request.cookies.get(COOKIE))
            if signed is None:
                return RedirectResponse(f"/admin/login?next={quote(request.url.path)}", status_code=303)
            if admin and not signed.is_admin:
                return render("message.html", request, signed, 403, title="Admins only",
                              message="Only an admin can open this page.")  # fmt: skip
            form: dict[str, list[str]] = {}
            if request.method == "POST":
                form = await read_form(request) or {}
                if not same_origin(request) or not auth.csrf_ok(signed, (form.get("csrf") or [""])[-1]):
                    stale = "This form was out of date. Go back, reload the page and try again."
                    return render("message.html", request, signed, 403, title="Please try again", message=stale)
            ctx = TenantContext(tenant_id, actor=signed.actor)
            try:
                return await run_in_threadpool(handler, request, ctx, signed, form)
            except (Refused, auth.AuthError, InvalidSettingError, ValueError, LookupError, PermissionError) as e:
                return await run_in_threadpool(handler, request, ctx, signed, {}, str(e))

        return endpoint

    def done(request: Request) -> RedirectResponse:
        return RedirectResponse(f"{request.url.path}?saved=1", status_code=303)

    def one(form: dict[str, list[str]], name: str, default: str = "") -> str:
        return (form.get(name) or [default])[-1].strip()

    # ── signing in and out ──────────────────────────────────────────────────────────────────────────────────

    async def login(request: Request) -> Response:
        tenant_id = await run_in_threadpool(tenant_for, request)
        if tenant_id is None:
            return HTMLResponse("<!doctype html><title>Not set up</title><p>No site uses this address.</p>",
                                status_code=404, headers=HEADERS)  # fmt: skip
        nxt = request.query_params.get("next", "/admin")
        nxt = nxt if nxt.startswith("/admin") and "//" not in nxt else "/admin"
        error = None
        if request.method == "POST":
            form = await read_form(request) or {}
            if not same_origin(request):
                error = "Please reload the page and try again."
            else:
                address = request.client.host if request.client else "?"
                try:
                    token = await run_in_threadpool(auth.sign_in, sessions, tenant_id, one(form, "email"),
                                                    (form.get("password") or [""])[-1], address)  # fmt: skip
                except auth.AuthError as e:
                    error = str(e)
                else:
                    response = RedirectResponse(nxt, status_code=303)
                    secure = request.url.scheme == "https"
                    response.set_cookie(COOKIE, token, max_age=auth.SESSION_DAYS * 86400, path="/admin",
                                        httponly=True, secure=secure, samesite="strict")  # fmt: skip
                    return response
        return render("login.html", request, None, 401 if error else 200, error=error, next=nxt)

    async def logout(request: Request) -> Response:
        tenant_id = await run_in_threadpool(tenant_for, request)
        form = await read_form(request) or {}
        token = request.cookies.get(COOKIE)
        if tenant_id is not None:
            signed = await run_in_threadpool(auth.signed_in, sessions, tenant_id, token)
            if signed and auth.csrf_ok(signed, (form.get("csrf") or [""])[-1]):
                await run_in_threadpool(auth.sign_out, sessions, tenant_id, token)
        response = RedirectResponse("/admin/login", status_code=303)
        response.delete_cookie(COOKIE, path="/admin")
        return response

    # ── status ──────────────────────────────────────────────────────────────────────────────────────────────

    def status(request, ctx, signed, form, error=None):
        with tenant_session(sessions, ctx) as s:
            tenant = s.get(Tenant, ctx.tenant_id)
            sched = s.get(TenantSchedule, ctx.tenant_id)
            count = lambda *where: s.scalar(select(func.count()).select_from(Lead).where(*where))  # noqa: E731
            arts = lambda *where: s.scalar(select(func.count()).select_from(Article).where(*where))  # noqa: E731
            numbers = [
                ("Story ideas waiting for an editor", count(Lead.status == "shortlisted")),
                ("Approved ideas being researched or drafted", count(Lead.status == "approved")),
                ("Drafts waiting for review in Directus", arts(Article.status == "in_review")),
                ("Articles held for an editor", arts(Article.status == "held")),
                ("Published in the last 24 hours",
                 arts(Article.status == "published", Article.first_published_at > func.now() - dt.timedelta(hours=24))),
            ]  # fmt: skip
            problems = []
            for row in s.scalars(select(TenantSecret).where(TenantSecret.status == "invalid")):
                problems.append(f"The key {row.name} was rejected ({row.check_message or 'no detail'}). Replace it.")
            if not settings.get(s, directus.URL_SETTING) or not _has_secret(s, directus.ACCESS_KEY_NAME):
                problems.append("Directus is not connected, so nothing can be published (Connections).")
            if not tenant.domain:
                problems.append("The website has no domain yet (Connections).")
            if s.scalar(select(func.count()).select_from(Author).where(Author.is_demo.is_(True), Author.active)):
                problems.append("Articles are signed by the demo author. Rename it in Directus to a real person.")
            for name, label in KEY_PROVIDERS:
                if not _has_secret(s, secret_name(name)) and not os.environ.get(f"NEWSPILOT_{name.upper()}_API_KEY"):
                    problems.append(f"No {label} key (AI page).")
        return render("status.html", request, signed, tenant=tenant, sched=sched, numbers=numbers, problems=problems)

    def _has_secret(s: Session, name: str) -> bool:
        return s.get(TenantSecret, (s.info["tenant_context"].tenant_id, name)) is not None

    # ── story ideas ─────────────────────────────────────────────────────────────────────────────────────────

    def ideas(request, ctx, signed, form, error=None):
        if form:
            decision, lead_id = one(form, "decision"), uuid.UUID(one(form, "lead"))
            with tenant_session(sessions, ctx) as s:
                if decision == "reject":
                    leads.reject(s, lead_id)
                elif decision in ("approve", "urgent"):
                    cat = one(form, "category")
                    if categories.all_active(s) and not cat:
                        raise Refused("Choose a category first.")
                    leads.approve(s, lead_id, uuid.UUID(cat) if cat else None, urgent=decision == "urgent")
                else:
                    raise Refused("Unknown decision.")
            return done(request)
        with tenant_session(sessions, ctx) as s:
            waiting = leads.waiting_for_editor(s, limit=50)
            cats = categories.all_active(s)
            for lead in waiting:
                s.expunge(lead)
            for c in cats:
                s.expunge(c)
        return render("ideas.html", request, signed, error=error, ideas=waiting, categories=cats)

    # ── settings ────────────────────────────────────────────────────────────────────────────────────────────

    def settings_page(request, ctx, signed, form, error=None):
        if form:
            with tenant_session(sessions, ctx) as s:
                for _, keys in SECTIONS:
                    for key in keys:
                        d = definition(key)
                        if d is None or not d.panel:
                            continue
                        raw = form.get(key)
                        if d.kind == "bool":
                            settings.put(s, key, bool(raw) and raw[-1] == "1")
                        elif raw is not None:
                            settings.put(s, key, raw[-1].strip() or None)
                mode = one(form, "publish_mode")
                if mode and mode != publish_mode.site_mode(s):
                    publish_mode.set_site_mode(s, mode)
            return done(request)
        with tenant_session(sessions, ctx) as s:
            sections = [
                (title, [(definition(k), settings.get(s, k)) for k in keys if definition(k) and definition(k).panel])
                for title, keys in SECTIONS
            ]
            mode = publish_mode.site_mode(s)
        return render("settings.html", request, signed, error=error, sections=sections, mode=mode)

    # ── categories and authors ──────────────────────────────────────────────────────────────────────────────

    def categories_page(request, ctx, signed, form, error=None):
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "default_author":
                    directus.set_default_author(s, one(form, "author"))
                elif action == "category":
                    cat = categories.by_slug(s, one(form, "category"))
                    if cat is None:
                        raise Refused("No such category.")
                    directus.set_category_author(s, cat.slug, one(form, "author") or None)
                    mode = one(form, "mode")
                    if signed.is_admin and mode in ("human", "auto", "site"):
                        current = cat.publish_mode or "site"
                        if mode != current:
                            publish_mode.set_category_mode(s, cat.id, None if mode == "site" else mode)
            return done(request)
        with tenant_session(sessions, ctx) as s:
            cats = list(s.scalars(select(Category).where(Category.active.is_(True)).order_by(Category.name)))
            people = list(s.scalars(select(Author).where(Author.active.is_(True)).order_by(Author.name)))
            site_mode = publish_mode.site_mode(s)
            for row in (*cats, *people):
                s.expunge(row)
        return render("categories.html", request, signed, error=error, categories=cats, authors=people,
                      site_mode=site_mode)  # fmt: skip

    # ── sources and outlets ─────────────────────────────────────────────────────────────────────────────────

    def sources_page(request, ctx, signed, form, error=None):
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "add_source":
                    sources.add(s, one(form, "url"), one(form, "name") or None)
                elif action in ("enable", "disable"):
                    sources.set_enabled(s, uuid.UUID(one(form, "source")), action == "enable")
                elif action == "remove_source":
                    sources.remove(s, uuid.UUID(one(form, "source")))
                elif action == "set_rule":
                    sources.set_rule(s, one(form, "domain"), one(form, "rule"), one(form, "note") or None)
                elif action in ("press_on", "press_off"):
                    sources.set_press_images(s, one(form, "domain"), action == "press_on")
                elif action == "remove_rule":
                    sources.remove_rule(s, one(form, "domain"))
                else:
                    raise Refused("Unknown action.")
            return done(request)
        with tenant_session(sessions, ctx) as s:
            feeds = sources.all_sources(s)
            rules = sources.all_rules(s)
            for row in (*feeds, *rules):
                s.expunge(row)
        return render("sources.html", request, signed, error=error, feeds=feeds, rules=rules)

    # ── connections ─────────────────────────────────────────────────────────────────────────────────────────

    def connections(request, ctx, signed, form, error=None):
        notice = None
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "directus":
                    settings.put(s, directus.URL_SETTING, one(form, "url") or None)
                    if one(form, "token"):
                        _store(store).put(s, directus.ACCESS_KEY_NAME, one(form, "token"))
                elif action == "slack":
                    settings.put(s, slack.CHANNEL_SETTING, one(form, "channel") or None)
                    for field, name in (("bot_token", slack.BOT_KEY_NAME), ("signing", slack.SIGNING_KEY_NAME)):
                        if one(form, field):
                            _store(store).put(s, name, one(form, field))
                elif action == "domain":
                    domain = one(form, "domain").lower().rstrip(".") or None
                    if domain and ("/" in domain or ":" in domain):
                        raise Refused("Enter the host name only, for example news.example.com.")
                    s.get(Tenant, ctx.tenant_id).domain = domain
                    s.flush()
                elif action != "slack_test":
                    raise Refused("Unknown action.")
            if action == "slack_test":
                try:
                    team = slack.send_test_message(sessions, ctx, client_factory=slack_factory, store=store)
                    notice = f"A test message was posted to Slack ({team})."
                except (slack.SlackNotReady, slack.SlackError) as e:
                    raise Refused(str(e)) from e
            else:
                return done(request)
        with tenant_session(sessions, ctx) as s:
            tenant = s.get(Tenant, ctx.tenant_id)
            info = {i.name: i for i in SecretStore(None).list(s)}
            values = {"directus_url": settings.get(s, directus.URL_SETTING) or "",
                      "channel": settings.get(s, slack.CHANNEL_SETTING) or "", "domain": tenant.domain or "",
                      "slug": tenant.slug}  # fmt: skip
        keys = {name: info.get(name) for name in (directus.ACCESS_KEY_NAME, slack.BOT_KEY_NAME, slack.SIGNING_KEY_NAME)}
        return render("connections.html", request, signed, error=error, notice=notice, v=values, keys=keys,
                      names={"directus": directus.ACCESS_KEY_NAME, "bot": slack.BOT_KEY_NAME,
                             "signing": slack.SIGNING_KEY_NAME})  # fmt: skip

    # ── AI keys and models ──────────────────────────────────────────────────────────────────────────────────

    def ai(request, ctx, signed, form, error=None):
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "keys":
                    for provider, _ in KEY_PROVIDERS:
                        if one(form, provider):
                            _store(store).put(s, secret_name(provider), one(form, provider))
                elif action == "models":
                    for stage in STAGES.values():
                        model = one(form, f"model.{stage.name}")
                        if not model:
                            continue
                        if not MODEL_ID.match(model):
                            raise Refused(f"{model!r} is not a model name such as vendor/model-name.")
                        current = dict(settings.get(s, f"models.{stage.name}") or stage.default)
                        if current.get("model") != model:
                            settings.put(s, f"models.{stage.name}", {**current, "model": model})
                else:
                    raise Refused("Unknown action.")
            return done(request)
        with tenant_session(sessions, ctx) as s:
            info = {i.name: i for i in SecretStore(None).list(s)}
            models = [(st, (settings.get(s, f"models.{st.name}") or st.default).get("model")) for st in STAGES.values()]
        keys = [(p, label, info.get(secret_name(p)), bool(os.environ.get(f"NEWSPILOT_{p.upper()}_API_KEY")))
                for p, label in KEY_PROVIDERS]  # fmt: skip
        return render("ai.html", request, signed, error=error, keys=keys, models=models)

    # ── people ──────────────────────────────────────────────────────────────────────────────────────────────

    def people(request, ctx, signed, form, error=None):
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "add":
                    auth.add_user(s, one(form, "email"), one(form, "name"), (form.get("password") or [""])[-1],
                                  one(form, "role"))  # fmt: skip
                elif action in ("enable", "disable"):
                    auth.set_active(s, uuid.UUID(one(form, "user")), action == "enable")
                elif action == "role":
                    auth.set_role(s, uuid.UUID(one(form, "user")), one(form, "role"))
                else:
                    raise Refused("Unknown action.")
            return done(request)
        with tenant_session(sessions, ctx) as s:
            team = list(s.scalars(select(PanelUser).order_by(PanelUser.name)))
            for row in team:
                s.expunge(row)
        return render("people.html", request, signed, error=error, team=team, min_password=auth.MIN_PASSWORD)

    def account(request, ctx, signed, form, error=None):
        if form:
            with tenant_session(sessions, ctx) as s:
                user = s.get(PanelUser, signed.user_id)
                if not auth.verify_password((form.get("current") or [""])[-1], user.password_hash):
                    raise Refused("Your current password is not right.")
                auth.set_password(s, signed.user_id, (form.get("new") or [""])[-1])
            response = RedirectResponse("/admin/login", status_code=303)
            response.delete_cookie(COOKIE, path="/admin")
            return response
        return render("account.html", request, signed, error=error, min_password=auth.MIN_PASSWORD)

    both = ["GET", "POST"]
    return [
        Route("/admin/login", login, methods=both),
        Route("/admin/logout", logout, methods=["POST"]),
        Route("/admin", view(status), methods=["GET"]),
        Route("/admin/ideas", view(ideas), methods=both),
        Route("/admin/sources", view(sources_page), methods=both),
        Route("/admin/categories", view(categories_page), methods=both),
        Route("/admin/account", view(account), methods=both),
        Route("/admin/settings", view(settings_page, admin=True), methods=both),
        Route("/admin/connections", view(connections, admin=True), methods=both),
        Route("/admin/ai", view(ai, admin=True), methods=both),
        Route("/admin/people", view(people, admin=True), methods=both),
    ]
