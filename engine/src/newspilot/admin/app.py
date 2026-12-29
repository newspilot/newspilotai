# SPDX-License-Identifier: AGPL-3.0-only
"""The admin panel's pages, as Starlette routes under /admin (added to `newspilot serve` by newspilot.web).

Editors can see the status, decide story ideas, manage sources and choose authors. Admins can also change settings,
publishing modes, connections, AI keys and models, and people. Pages are plain HTML forms: no scripts at all.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import os
import smtplib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from jinja2 import Environment, PackageLoader, pass_context, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUpload
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from newspilot import (
    api,
    audit,
    categories,
    config,
    directus,
    leads,
    linking,
    newsletter,
    publish_mode,
    refresh,
    settings,
    slack,
    sources,
    timezones,
)
from newspilot.admin import auth
from newspilot.db.models import (
    Article,
    Author,
    Category,
    Lead,
    NewsletterIssue,
    NewsletterSubscriber,
    PanelUser,
    Tenant,
    TenantSchedule,
    TenantSecret,
)
from newspilot.directus_schema import CATEGORIES
from newspilot.image_search import dimensions
from newspilot.llm.keys import secret_name
from newspilot.llm.stages import MODEL_ID, STAGES
from newspilot.secret_store import LocalKeyProvider, SecretStore
from newspilot.settings_registry import InvalidSettingError, definition
from newspilot.tenancy import TenantContext, tenant_for_domain, tenant_id_for_slug, tenant_session

LOG = logging.getLogger("newspilot.admin")
COOKIE = "np_admin"
MAX_FORM_BYTES = 256 * 1024
SUBSCRIBERS_SHOWN = 200
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


@dataclass(frozen=True)
class Card:
    """A card on a settings page: its own form and Save button."""

    id: str
    title: str
    subtitle: str
    icon: str
    keys: tuple[str, ...]
    publish_mode: bool = False  # also shows who approves final articles
    tenant: tuple[str, ...] = ()  # site fields stored on the tenant (name, publisher), not as settings
    look: bool = False  # logo upload, colour scheme and font


TENANT_FIELDS = {
    "name": ("Site name", "Shown in the header, in feeds and in search results."),
    "publisher_name": ("Publisher", "The person or organisation legally responsible for the site."),
    "publisher_contact": ("Public contact", "An email address or web page where readers can reach you."),
}
PALETTES = (("Ink blue", "#1a56db"), ("Crimson", "#b3261e"), ("Forest", "#1b7f4b"), ("Violet", "#5b2fd6"),
            ("Charcoal", "#333842"), ("Saffron", "#b45309"))  # fmt: skip
MAX_LOGO_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_BYTES = MAX_LOGO_BYTES + 64 * 1024
SETUP_DONE = "setup.done"  # set when the first-run wizard is finished or skipped


# The settings pages, as the site owner chose them. Directus and Slack are on Connections; models on Models.
SETTINGS_PAGES: dict[str, tuple[str, str, tuple[Card, ...]]] = {
    "/admin/publishing": ("Publishing", "Who approves articles, how fast they go out, which story ideas reach your "
                          "editors, and links between your articles. Each card saves on its own.", (
        Card("schedule", "Schedule & approval", "Who approves final articles, and how fast new ones go out.", "clock",
             ("publish.min_gap_minutes", "publish.daily_limit"), publish_mode=True),
        Card("ideas", "Story filter", "Only ideas worth writing reach your editors.", "shield",
             ("leads.min_score", "slack.post_every_minutes")),
        Card("links", "Internal links", "Links between your own articles, on words already in the text.", "link",
             ("links.internal", "links.max_internal")),
    )),
    "/admin/site": ("Site & website", "Who you are, what the site is for, and how the built-in website looks. "
                    "The setup wizard asked these; change them here any time.", (
        Card("site", "Site", "Name, language, time zone and who publishes it.", "globe",
             ("site.language", "site.timezone"),
             tenant=("name", "publisher_name", "publisher_contact")),
        Card("about", "About", "What the site covers, and what it is for.", "info", ("site.audience", "site.about")),
        Card("look", "Look", "Logo, colours and type for the built-in website.", "layout",
             ("website.logo", "website.accent", "website.font"), look=True),
        Card("website", "Website", "The footer, and telling search engines about new articles.", "send",
             ("website.footer", "indexnow.enabled")),
    )),
    "/admin/advanced": ("Advanced", "Quality limits and how often feeds are read. The defaults suit most sites.", (
        Card("quality", "Quality gate", "When a draft passes, or is held for an editor.", "check",
             ("quality.min_score", "info_gain.min", "draft.min_words")),
        Card("originality", "Originality", "How much of a source an article may repeat.", "copy",
             ("quality.max_copy_run", "quality.max_quote_words")),
        Card("scouting", "Scouting", "How often feeds are read, and which items are still news.", "rss",
             ("schedule.scout_minutes", "scout.max_age_hours")),
    )),
}  # fmt: skip
NEWSLETTER_CARD = Card("newsletter", "Newsletter", "A digest of your new articles for readers who signed up on your "
                       "website.", "mail", ("newsletter.enabled", "newsletter.frequency", "newsletter.day",
                                            "newsletter.time", "newsletter.max_articles"))  # fmt: skip
SMTP_CARD = Card("smtp", "Email (SMTP)", "Sends the newsletter and its confirmation emails, through your own email "
                 "provider.", "mail", ("smtp.host", "smtp.port", "smtp.security", "smtp.username",
                                       "smtp.from_address"))  # fmt: skip
ON_OTHER_PAGES = {"directus.url", "slack.channel", *NEWSLETTER_CARD.keys, *SMTP_CARD.keys}
KEY_PROVIDERS = [("openrouter", "OpenRouter", "Runs every AI step: writing, checking, scoring and images."),
                 ("exa", "Exa", "Finds other coverage of a story for research.")]  # fmt: skip
# (group, [(path, label, icon, admins only)])
NAV = [
    (None, [("/admin", "Dashboard", "grid", False), ("/admin/ideas", "Story ideas", "inbox", False)]),
    ("Content", [("/admin/publishing", "Publishing", "send", True), ("/admin/sources", "Feeds & outlets", "rss", False),
                 ("/admin/refresh", "Refresh an article", "refresh", False),
                 ("/admin/newsletter", "Newsletter", "mail", True),
                 ("/admin/categories", "Categories & authors", "tag", False)]),
    ("Setup", [("/admin/site", "Site & website", "globe", True), ("/admin/connections", "Connections", "plug", True),
               ("/admin/keys", "AI & keys", "key", True), ("/admin/api", "API", "code", True),
               ("/admin/models", "Models", "cpu", True),
               ("/admin/people", "People", "users", True), ("/admin/advanced", "Advanced", "shield", True)]),
]  # fmt: skip


SETUP_STEPS = (
    ("site", "Your site", "Its name, language and who publishes it."),
    ("about", "About", "What the site covers, and what it is for."),
    ("directus", "Connect Directus", "Where your articles, categories and logo are kept."),
    ("look", "Look", "Your logo, colours and type."),
    ("categories", "Categories", "The sections of your site."),
)
SETUP_CARDS = {c.id: c for c in SETTINGS_PAGES["/admin/site"][2] if c.id in ("site", "about", "look")}


def panel_keys() -> set[str]:
    return {k for _, _, cards in SETTINGS_PAGES.values() for c in cards for k in c.keys}


env = Environment(loader=PackageLoader("newspilot.admin", "templates"), autoescape=select_autoescape(["html"]))


@pass_context
def _when(context, value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """A time in the site's time zone, with the zone's abbreviation."""
    if not value:
        return ""
    local = value.astimezone(context.get("zone") or timezones.zone("UTC"))
    return f"{local.strftime(fmt)} {local.tzname()}" if "%H" in fmt else local.strftime(fmt)


env.filters["when"] = _when
env.globals["timezone_names"] = timezones.names


class Refused(ValueError):
    """A change the person asked for was refused; the message is shown to them."""


def _store(store) -> SecretStore:
    return store or SecretStore(LocalKeyProvider.from_env())


def create_routes(
    sessions: sessionmaker[Session], *, store=None, slack_factory=None, cms_factory=None, mailer=None
) -> list[Route]:
    def tenant_for(request: Request) -> uuid.UUID | None:
        host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower().rstrip(".")
        tenant_id = tenant_for_domain(sessions, host) if host else None
        if tenant_id is None and os.environ.get("NEWSPILOT_SITE"):
            tenant_id = tenant_id_for_slug(sessions, os.environ["NEWSPILOT_SITE"].strip())
        return tenant_id

    def render(name: str, request: Request, signed: auth.Signed | None, status: int = 200, **ctx) -> HTMLResponse:
        nav = [
            (group, [(p, label, icon) for p, label, icon, admin_only in items if signed.is_admin or not admin_only])
            for group, items in NAV
        ] if signed else []  # fmt: skip
        body = env.get_template(name).render(
            signed=signed, nav=nav, path=request.url.path, saved=request.query_params.get("saved") or "",
            site_name=getattr(request.state, "site_name", ""), zone=getattr(request.state, "zone", None), **ctx,
        )  # fmt: skip
        return HTMLResponse(body, status_code=status, headers=HEADERS)

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not origin:
            return True  # some browsers send neither; the CSRF token still has to match
        return (urlsplit(origin).netloc or "").lower() == (request.headers.get("host") or "").lower()

    async def read_form(request: Request) -> dict[str, list] | None:
        """The submitted form as {name: [values]}. A file (only the logo) becomes (filename, type, bytes)."""
        declared = request.headers.get("content-length", "")
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            if not declared.isdigit() or int(declared) > MAX_UPLOAD_BYTES:
                return None
            parsed = await request.form(max_files=1, max_fields=100, max_part_size=MAX_UPLOAD_BYTES)
            out: dict[str, list] = {}
            for key, value in parsed.multi_items():
                if isinstance(value, StarletteUpload):
                    value = (value.filename or "", value.content_type or "", await value.read(MAX_UPLOAD_BYTES + 1))
                out.setdefault(key, []).append(value)
            await parsed.close()
            return out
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
            request.state.site_name, request.state.zone = await run_in_threadpool(_site_name, ctx)
            try:
                return await run_in_threadpool(handler, request, ctx, signed, form)
            except (Refused, auth.AuthError, InvalidSettingError, ValueError, LookupError, PermissionError) as e:
                return await run_in_threadpool(handler, request, ctx, signed, {}, str(e))

        return endpoint

    def _site_name(ctx: TenantContext):
        with tenant_session(sessions, ctx) as s:
            return s.get(Tenant, ctx.tenant_id).name, timezones.site_zone(s)

    def done(request: Request, card: str = "1") -> RedirectResponse:
        card = card if card.replace("-", "").isalnum() else "1"
        return RedirectResponse(f"{request.url.path}?saved={card}", status_code=303)

    def one(form: dict[str, list], name: str, default: str = "") -> str:
        value = (form.get(name) or [default])[-1]
        return value.strip() if isinstance(value, str) else default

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
            if signed.is_admin and not settings.get(s, SETUP_DONE):
                return RedirectResponse("/admin/setup", status_code=303)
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
            if config.single_user():
                problems.append(
                    "The engine uses one database user (NEWSPILOT_SINGLE_DB_USER). Sites are still kept apart, but "
                    "a second, limited user adds a safety layer: see docs/deploy.md."
                )
            if s.scalar(select(func.count()).select_from(Author).where(Author.is_demo.is_(True), Author.active)):
                problems.append("Articles are signed by the demo author. Rename it in Directus to a real person.")
            for name, label, _ in KEY_PROVIDERS:
                if not _has_secret(s, secret_name(name)) and not os.environ.get(f"NEWSPILOT_{name.upper()}_API_KEY"):
                    problems.append(f"No {label} key (AI & keys).")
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

    # ── refreshing an article ───────────────────────────────────────────────────────────────────────────────

    def refresh_page(request, ctx, signed, form, error=None):
        if form:
            with tenant_session(sessions, ctx) as s:
                refresh.request(s, one(form, "url"))
            return done(request)
        with tenant_session(sessions, ctx) as s:
            rows = refresh.recent(s)
            names = {f"user:panel:{u.id}": u.name for u in s.scalars(select(PanelUser))}
            tenant = s.get(Tenant, ctx.tenant_id)
            domain = tenant.domain
        for row in rows:
            row["asked_by"] = names.get(row["asked_by"], row["asked_by"])
        return render("refresh.html", request, signed, error=error, refreshes=rows, domain=domain)

    # ── the newsletter ──────────────────────────────────────────────────────────────────────────────────────

    def newsletter_page(request, ctx, signed, form, error=None):
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "settings":
                    save_card(s, ctx, NEWSLETTER_CARD, form)
                elif action == "skip":
                    nxt = newsletter.next_send(s)
                    if nxt is None or nxt[0] != one(form, "period"):
                        raise Refused("That newsletter is no longer the next one. Reload the page.")
                    newsletter.skip(s, *nxt)
                elif action == "remove":
                    newsletter.remove(s, uuid.UUID(one(form, "subscriber")))
                else:
                    raise Refused("Unknown action.")
            return done(request, action)
        shown = newsletter.preview(sessions, ctx, client_factory=cms_factory, store=store)
        with tenant_session(sessions, ctx) as s:
            card = card_values(s, ctx, NEWSLETTER_CARD)
            numbers = newsletter.counts(s)
            people = [
                (r.id, r.email, r.status, r.created_at, r.confirmed_at)
                for r in s.scalars(
                    select(NewsletterSubscriber)
                    .order_by(NewsletterSubscriber.created_at.desc())
                    .limit(SUBSCRIBERS_SHOWN)
                )
            ]
            issues = list(s.scalars(select(NewsletterIssue).order_by(NewsletterIssue.created_at.desc()).limit(10)))
            for issue in issues:
                s.expunge(issue)
            enabled = settings.get(s, "newsletter.enabled")
        return render("newsletter.html", request, signed, error=error, card=card, preview=shown, counts=numbers,
                      people=people, issues=issues, enabled=enabled, shown_max=SUBSCRIBERS_SHOWN)  # fmt: skip

    def subscribers_csv(request, ctx, signed, form, error=None):
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["email", "status", "signed_up", "confirmed", "unsubscribed"])
        with tenant_session(sessions, ctx) as s:
            for r in s.scalars(select(NewsletterSubscriber).order_by(NewsletterSubscriber.created_at)):
                email = "'" + r.email if r.email[:1] in "=+-@" else r.email  # never a spreadsheet formula
                writer.writerow([email, r.status, *(v.isoformat() if v else "" for v in
                                                    (r.created_at, r.confirmed_at, r.unsubscribed_at))])  # fmt: skip
            audit.record(s, "newsletter.exported", target_type="newsletter", target_id="subscribers")
        download = {"Content-Disposition": 'attachment; filename="subscribers.csv"', "Cache-Control": "no-store"}
        return Response(out.getvalue(), media_type="text/csv; charset=utf-8", headers={**HEADERS, **download})

    # ── settings pages (cards) ──────────────────────────────────────────────────────────────────────────────

    def save_card(s: Session, ctx: TenantContext, card: Card, form: dict[str, list]) -> None:
        """Save one card's fields. Used by the settings pages and the setup wizard."""
        tenant = s.get(Tenant, ctx.tenant_id)
        for field in card.tenant:
            value = one(form, field)
            if field == "name" and not value:
                raise Refused("The site needs a name.")
            if len(value) > 300:
                raise Refused(f"{TENANT_FIELDS[field][0]} is too long.")
            setattr(tenant, field, value or None if field != "name" else value)
        if card.tenant:
            tenant.updated_at = func.now()
            s.flush()
            audit.record(s, "tenant.details", target_type="tenant", target_id=tenant.slug,
                         details={f: getattr(tenant, f) for f in card.tenant})  # fmt: skip
        for key in card.keys:
            d = definition(key)
            if d is None or not d.panel or (card.look and key in ("website.logo", "website.accent")):
                continue
            raw = form.get(key)
            if d.kind == "bool":
                settings.put(s, key, bool(raw) and raw[-1] == "1")
            elif raw is not None:
                settings.put(s, key, str(raw[-1]).strip() or None)
        if card.look:
            palette = one(form, "palette")
            colour = one(form, "accent_custom") if palette == "custom" else palette
            if colour:
                settings.put(s, "website.accent", colour)
            if one(form, "remove_logo") == "1":
                settings.put(s, "website.logo", None)
            upload = (form.get("logo") or [None])[-1]
            if isinstance(upload, tuple) and upload[2]:
                settings.put(s, "website.logo", _upload_logo(s, ctx, tenant.name, upload[2]))
        if card.publish_mode:
            mode = one(form, "publish_mode")
            if mode and mode != publish_mode.site_mode(s):
                publish_mode.set_site_mode(s, mode)

    def _upload_logo(s: Session, ctx: TenantContext, site: str, data: bytes) -> str:
        if len(data) > MAX_LOGO_BYTES:
            raise Refused("The logo is too large: use an image under 2 MB.")
        found = dimensions(data)
        if found is None:
            raise Refused("Upload the logo as a PNG, JPEG or WebP image (SVG files are not accepted).")
        cfg = directus.config(s, store)
        if cfg is None:
            raise Refused("Connect Directus first: the logo is kept in Directus Files.")
        media_type = found[0]
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[media_type]
        return (cms_factory or directus.DirectusClient)(cfg.url, cfg.token).upload(
            data, f"logo.{ext}", media_type, title=f"{site} logo", description="The site's logo"
        )

    def card_values(s: Session, ctx: TenantContext, card: Card) -> dict[str, Any]:
        tenant = s.get(Tenant, ctx.tenant_id)
        fields = [
            (definition(k), settings.get(s, k))
            for k in card.keys
            if definition(k) and definition(k).panel and not (card.look and k in ("website.logo", "website.accent"))
        ]
        return {
            "card": card, "fields": fields,
            "tenant": [(f, *TENANT_FIELDS[f], getattr(tenant, f) or "") for f in card.tenant],
            "accent": settings.get(s, "website.accent"), "logo": settings.get(s, "website.logo"),
            "mode": publish_mode.site_mode(s),
        }  # fmt: skip

    def settings_page(request, ctx, signed, form, error=None):
        title, subtitle, cards = SETTINGS_PAGES[request.url.path]
        if form:
            card = next((c for c in cards if c.id == one(form, "card")), None)
            if card is None:
                raise Refused("Unknown card.")
            with tenant_session(sessions, ctx) as s:
                save_card(s, ctx, card, form)
            return done(request, card.id)
        with tenant_session(sessions, ctx) as s:
            shown = [card_values(s, ctx, c) for c in cards]
        return render("settings.html", request, signed, error=error, title=title, subtitle=subtitle, cards=shown,
                      palettes=PALETTES)  # fmt: skip

    # ── the setup wizard ────────────────────────────────────────────────────────────────────────────────────

    def setup(request, ctx, signed, form, error=None):
        steps = [step for step, _, _ in SETUP_STEPS]
        step = request.query_params.get("step", steps[0])
        if step not in steps:
            step = steps[0]
        n = steps.index(step)
        if form:
            go = one(form, "go", "save")
            if go == "finish_later":
                with tenant_session(sessions, ctx) as s:
                    settings.put(s, SETUP_DONE, True)
                return RedirectResponse("/admin", status_code=303)
            if go == "save":
                with tenant_session(sessions, ctx) as s:
                    if step == "directus":
                        _save_directus(s, form)
                    elif step == "categories":
                        _add_categories(s, ctx, one(form, "categories"))
                    else:
                        save_card(s, ctx, SETUP_CARDS[step], form)
            if n + 1 >= len(steps):
                with tenant_session(sessions, ctx) as s:
                    settings.put(s, SETUP_DONE, True)
                return RedirectResponse("/admin?saved=setup", status_code=303)
            return RedirectResponse(f"/admin/setup?step={steps[n + 1]}", status_code=303)
        with tenant_session(sessions, ctx) as s:
            values = card_values(s, ctx, SETUP_CARDS[step]) if step in SETUP_CARDS else {}
            directus_url = settings.get(s, directus.URL_SETTING) or ""
            has_token = s.get(TenantSecret, (ctx.tenant_id, directus.ACCESS_KEY_NAME)) is not None
            connected = bool(directus_url and has_token)
            cats = [c.name for c in categories.all_active(s)]
        return render("setup.html", request, signed, error=error, steps=SETUP_STEPS, step=step, n=n, v=values,
                      palettes=PALETTES, directus_url=directus_url, has_token=has_token, connected=connected,
                      existing=cats)  # fmt: skip

    def _save_directus(s: Session, form) -> None:
        settings.put(s, directus.URL_SETTING, one(form, "url") or None)
        if one(form, "token"):
            _store(store).put(s, directus.ACCESS_KEY_NAME, one(form, "token"))

    def _add_categories(s: Session, ctx: TenantContext, text: str) -> int:
        """Create categories in Directus from lines such as "Politics: elections, government and policy"."""
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            return 0
        cfg = directus.config(s, store)
        if cfg is None:
            raise Refused("Connect Directus first: categories are kept in Directus.")
        cms = (cms_factory or directus.DirectusClient)(cfg.url, cfg.token)
        existing = {c.slug for c in categories.all_active(s)}
        added = 0
        for line in lines[:50]:
            name, _, description = line.partition(":")
            name = " ".join(name.split())[:80]
            slug = directus.slugify(name, "")
            if not slug:
                raise Refused(f"{name!r} needs letters or digits for its address; try a Latin-letter name.")
            if slug in existing:
                continue
            cms.create(CATEGORIES, {"name": name, "slug": slug, "description": description.strip()[:300] or None})
            existing.add(slug)
            added += 1
        s.flush()
        directus.sync(sessions, ctx, cms)
        return added

    # ── categories and authors ──────────────────────────────────────────────────────────────────────────────

    def categories_page(request, ctx, signed, form, error=None):
        if form:
            action = one(form, "action")
            with tenant_session(sessions, ctx) as s:
                if action == "default_author":
                    directus.set_default_author(s, one(form, "author"))
                elif action == "add_category":
                    if not signed.is_admin:
                        raise Refused("Only an admin can add categories.")
                    name, description = one(form, "name"), one(form, "description")
                    _add_categories(s, ctx, f"{name}: {description}" if description else name)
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
            return done(request, action if action in ("default_author", "add_category") else "1")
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
            return done(request, action if action in ("add_source", "set_rule") else "1")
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
                elif action == "smtp":
                    save_card(s, ctx, SMTP_CARD, form)
                    if one(form, "password"):
                        _store(store).put(s, newsletter.SMTP_KEY_NAME, one(form, "password"))
                elif action == "domain":
                    domain = one(form, "domain").lower().rstrip(".") or None
                    if domain and ("/" in domain or ":" in domain):
                        raise Refused("Enter the host name only, for example news.example.com.")
                    s.get(Tenant, ctx.tenant_id).domain = domain
                    s.flush()
                elif action not in ("slack_test", "smtp_test"):
                    raise Refused("Unknown action.")
            if action == "smtp_test":
                try:
                    newsletter.send_test(sessions, ctx, signed.email, mailer=mailer, store=store)
                    notice = f"A test email was sent to {signed.email}."
                except (newsletter.NewsletterError, OSError, smtplib.SMTPException) as e:
                    raise Refused(f"The test email was not sent: {e}") from e
            elif action == "slack_test":
                try:
                    team = slack.send_test_message(sessions, ctx, client_factory=slack_factory, store=store)
                    notice = f"A test message was posted to Slack ({team})."
                except (slack.SlackNotReady, slack.SlackError) as e:
                    raise Refused(str(e)) from e
            else:
                return done(request, action)
        with tenant_session(sessions, ctx) as s:
            tenant = s.get(Tenant, ctx.tenant_id)
            info = {i.name: i for i in SecretStore(None).list(s)}
            values = {"directus_url": settings.get(s, directus.URL_SETTING) or "",
                      "channel": settings.get(s, slack.CHANNEL_SETTING) or "", "domain": tenant.domain or "",
                      "slug": tenant.slug}  # fmt: skip
            smtp = card_values(s, ctx, SMTP_CARD)
        keys = {name: info.get(name) for name in (directus.ACCESS_KEY_NAME, slack.BOT_KEY_NAME, slack.SIGNING_KEY_NAME,
                                                  newsletter.SMTP_KEY_NAME)}  # fmt: skip
        names = {"directus": directus.ACCESS_KEY_NAME, "bot": slack.BOT_KEY_NAME, "signing": slack.SIGNING_KEY_NAME,
                 "smtp": newsletter.SMTP_KEY_NAME}  # fmt: skip
        return render("connections.html", request, signed, error=error, notice=notice, v=values, keys=keys, smtp=smtp,
                      names=names)  # fmt: skip

    # ── AI keys and models ──────────────────────────────────────────────────────────────────────────────────

    def keys_page(request, ctx, signed, form, error=None):
        if form:
            provider = one(form, "provider")
            if provider not in {p for p, _, _ in KEY_PROVIDERS} or not one(form, "key"):
                raise Refused("Paste the key first.")
            with tenant_session(sessions, ctx) as s:
                _store(store).put(s, secret_name(provider), one(form, "key"))
            return done(request, provider)
        with tenant_session(sessions, ctx) as s:
            info = {i.name: i for i in SecretStore(None).list(s)}
        keys = [(p, label, purpose, info.get(secret_name(p)), bool(os.environ.get(f"NEWSPILOT_{p.upper()}_API_KEY")))
                for p, label, purpose in KEY_PROVIDERS]  # fmt: skip
        return render("keys.html", request, signed, error=error, keys=keys)

    def api_page(request, ctx, signed, form, error=None):
        created = None
        if form:
            with tenant_session(sessions, ctx) as s:
                if one(form, "action") == "create":
                    row, created = api.create_key(s, one(form, "name"))
                elif one(form, "action") == "revoke":
                    api.revoke_key(s, uuid.UUID(one(form, "key")))
                    return done(request, "revoked")
                else:
                    raise Refused("Unknown action.")
        with tenant_session(sessions, ctx) as s:
            keys, base = api.list_keys(s), linking.site_base(s, ctx.tenant_id)
        return render("api.html", request, signed, error=error, keys=keys, created=created, max_keys=api.MAX_KEYS,
                      base=f"{base}/api/v1" if base else "")  # fmt: skip

    def models_page(request, ctx, signed, form, error=None):
        if form:
            with tenant_session(sessions, ctx) as s:
                for stage in STAGES.values():
                    model = one(form, f"model.{stage.name}")
                    if not model:
                        continue
                    if not MODEL_ID.match(model):
                        raise Refused(f"{model!r} is not a model name such as vendor/model-name.")
                    current = dict(settings.get(s, f"models.{stage.name}") or stage.default)
                    if current.get("model") != model:
                        settings.put(s, f"models.{stage.name}", {**current, "model": model})
            return done(request, "models")
        with tenant_session(sessions, ctx) as s:
            models = [(st, (settings.get(s, f"models.{st.name}") or st.default).get("model")) for st in STAGES.values()]
        return render("models.html", request, signed, error=error, models=models)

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
        Route("/admin/refresh", view(refresh_page), methods=both),
        Route("/admin/newsletter", view(newsletter_page, admin=True), methods=both),
        Route("/admin/newsletter/subscribers.csv", view(subscribers_csv, admin=True), methods=["GET"]),
        Route("/admin/account", view(account), methods=both),
        Route("/admin/setup", view(setup, admin=True), methods=both),
        *[Route(path, view(settings_page, admin=True), methods=both) for path in SETTINGS_PAGES],
        Route("/admin/connections", view(connections, admin=True), methods=both),
        Route("/admin/keys", view(keys_page, admin=True), methods=both),
        Route("/admin/api", view(api_page, admin=True), methods=both),
        Route("/admin/models", view(models_page, admin=True), methods=both),
        Route("/admin/people", view(people, admin=True), methods=both),
    ]
