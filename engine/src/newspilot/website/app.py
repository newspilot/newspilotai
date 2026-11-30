# SPDX-License-Identifier: AGPL-3.0-only
"""The website's pages and files, as Starlette routes (added to `newspilot serve` by newspilot.web).

Pages: home, sections (/<section>/), articles (/<section>/<slug>), authors, tags, search and fixed pages
(/legal/<slug>). Files: /feed.xml, /sitemap.xml, /news-sitemap.xml, /robots.txt, /llms.txt and /media/<file>.
"""

from __future__ import annotations

import colorsys
import datetime as dt
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jinja2 import Environment, PackageLoader, pass_context, select_autoescape
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from newspilot import directus, indexnow, newsletter, settings, timezones
from newspilot.db.models import Tenant
from newspilot.tenancy import TenantContext, tenant_for_domain, tenant_id_for_slug, tenant_session
from newspilot.website import seo
from newspilot.website.content import Cache, DirectusContent, Summary, slugify

LOG = logging.getLogger("newspilot.website")
PAGE_SIZE = 20
MAX_PAGE = 500
SITE_ENV = "NEWSPILOT_SITE"  # for local testing: the site to show when no domain matches
SITE_CACHE_SECONDS = 60
WIDTHS = (320, 640, 960, 1280, 1920)
AUTO_LABEL = newsletter.AUTO_LABEL
SIGNUPS_PER_ADDRESS = 5
SIGNUP_WINDOW = 600
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; script-src 'none'; "
        "frame-src https://www.youtube.com https://www.youtube-nocookie.com https://player.vimeo.com; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
    ),
}
_FILE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

env = Environment(loader=PackageLoader("newspilot.website", "templates"), autoescape=select_autoescape(["html"]))


@pass_context
def _date(context, value: dt.datetime | None) -> str:
    """A date as readers expect it, in the site's time zone."""
    if not value:
        return ""
    site = context.get("site")
    value = value.astimezone(site.zone if site is not None else dt.UTC)
    return f"{value.day} {value:%B %Y}"


env.filters["date"] = _date
env.filters["iso"] = seo.iso
env.filters["slug"] = slugify


def text_on(hex_colour: str) -> str:
    """Black or white, whichever reads better on the colour (WCAG relative luminance)."""
    r, g, b = (int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    lum = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    luminance = 0.2126 * lum[0] + 0.7152 * lum[1] + 0.0722 * lum[2]
    return "#000000" if luminance > 0.179 else "#ffffff"


def lighter(hex_colour: str) -> str:
    """The accent made light enough to read on a dark background (for dark mode)."""
    r, g, b = (int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
    h, lightness, s = colorsys.rgb_to_hls(r, g, b)
    r, g, b = colorsys.hls_to_rgb(h, max(lightness, 0.7), s)
    return "#" + "".join(f"{round(c * 255):02x}" for c in (r, g, b))


@dataclass
class Site:
    tenant_id: uuid.UUID
    name: str
    publisher: str
    base_url: str
    language: str
    description: str
    logo: str | None
    accent: str
    footer: str
    content: Any
    about: str = ""
    contact: str = ""
    font: str = "mixed"
    timezone: str = "UTC"
    newsletter: bool = False  # sign-up is offered: the newsletter is on, with email and a domain set up

    @property
    def zone(self) -> ZoneInfo:
        return timezones.zone(self.timezone)

    @property
    def fonts(self) -> dict[str, str]:
        """Headline and text fonts for the chosen style (website.font)."""
        sans = (
            'system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",Ubuntu,Cantarell,"Helvetica Neue",Arial,sans-serif'
        )
        serif = 'Georgia,"Iowan Old Style","Noto Serif",serif'
        head, text = {"classic": (serif, serif), "modern": (sans, sans)}.get(self.font, (sans, serif))
        return {"head": head, "text": text}

    @property
    def theme(self) -> dict[str, str]:
        return {"accent": self.accent, "on_accent": text_on(self.accent), "accent_dark": lighter(self.accent)}


class NotSetUp(Exception):
    """This host belongs to no site, or the site has no Directus yet."""


def create_routes(sessions: sessionmaker[Session], *, client_factory=None, store=None) -> list[Route]:
    cache = Cache()
    factory = client_factory or directus.DirectusClient

    def load_site(host: str, scheme: str) -> Site:
        tenant_id = tenant_for_domain(sessions, host) if host else None
        if tenant_id is None and os.environ.get(SITE_ENV):
            tenant_id = tenant_id_for_slug(sessions, os.environ[SITE_ENV].strip())
        if tenant_id is None:
            raise NotSetUp("no site uses this address")
        with tenant_session(sessions, TenantContext(tenant_id, actor="system:website")) as s:
            tenant = s.get(Tenant, tenant_id)
            if tenant is None or tenant.status != "active":
                raise NotSetUp("this site is not active")
            cfg = directus.config(s, store)
            if cfg is None:
                raise NotSetUp("this site has no Directus yet")
            base = f"https://{tenant.domain}" if tenant.domain else f"{scheme}://{host}"
            content = DirectusContent(directus.client_for(cfg, factory), cms_url=cfg.url, cache=cache, key=tenant_id)
            return Site(
                tenant_id=tenant_id, name=tenant.name, publisher=tenant.publisher_name or tenant.name, base_url=base,
                language=settings.get(s, "site.language") or "en", description=settings.get(s, "site.audience") or "",
                logo=(settings.get(s, "website.logo") or "").lower() or None,
                accent=settings.get(s, "website.accent") or "#1a56db", footer=settings.get(s, "website.footer") or "",
                about=settings.get(s, "site.about") or "", contact=tenant.publisher_contact or "",
                font=settings.get(s, "website.font") or "mixed", timezone=settings.get(s, "site.timezone") or "UTC",
                newsletter=bool(settings.get(s, "newsletter.enabled") and tenant.domain
                                and newsletter.smtp_config(s, store) is not None),
                content=content,
            )  # fmt: skip

    def site_for(request: Request) -> Site:
        host = (request.headers.get("host") or "").split(":", 1)[0].strip().lower().rstrip(".")
        return cache.get(("site", host, request.url.scheme), SITE_CACHE_SECONDS,
                         lambda: load_site(host, request.url.scheme))  # fmt: skip

    def page(name: str, site: Site, status: int = 200, *, private: bool = False, **ctx) -> HTMLResponse:
        sections = site.content.sections()
        pages = site.content.pages()
        body = env.get_template(name).render(site=site, sections=sections, legal=pages, auto_label=AUTO_LABEL, **ctx)
        cache = "no-store" if private else "public, max-age=60"
        return HTMLResponse(body, status_code=status, headers={**SECURITY_HEADERS, "Cache-Control": cache})

    def text(body: str, media_type: str, max_age: int = 300) -> Response:
        return Response(body, media_type=media_type, headers={"Cache-Control": f"public, max-age={max_age}",
                                                               "X-Content-Type-Options": "nosniff"})  # fmt: skip

    def handler(fn):
        """Run a page in a thread (Directus calls block), and turn problems into friendly pages."""

        async def endpoint(request: Request) -> Response:
            try:
                site = await run_in_threadpool(site_for, request)
            except NotSetUp as e:
                return HTMLResponse(f"<!doctype html><title>Not set up</title><p>{e}.</p>", status_code=404)
            try:
                return await run_in_threadpool(fn, request, site)
            except (directus.DirectusError, OSError) as e:
                LOG.warning("site %s: content unavailable: %s", site.tenant_id, e)
                return page("error.html", site, 503, title="Temporarily unavailable",
                            message="This page cannot be shown right now. Please try again in a minute.")  # fmt: skip

        return endpoint

    def not_found(site: Site) -> HTMLResponse:
        return page("error.html", site, 404, title="Page not found",
                    message="There is nothing at this address. It may have moved.")  # fmt: skip

    def page_number(request: Request) -> int | None:
        raw = request.query_params.get("page", "1")
        return int(raw) if raw.isdigit() and 1 <= int(raw) <= MAX_PAGE else None

    def listing(request, site, *, title, path, schema, intro="", description="", section=None, author=None, items=None):
        n = page_number(request)
        if n is None:
            return not_found(site)
        if items is None:
            items = site.content.latest(limit=PAGE_SIZE + 1, offset=(n - 1) * PAGE_SIZE, section=section, author=author)
        else:
            items = items[(n - 1) * PAGE_SIZE : n * PAGE_SIZE + 1]
        if n > 1 and not items:
            return not_found(site)
        more, items = len(items) > PAGE_SIZE, items[:PAGE_SIZE]
        return page("list.html", site, title=title, path=path, intro=intro, description=description, items=items,
                    page=n, more=more, schema=schema(items))  # fmt: skip

    # ── pages ───────────────────────────────────────────────────────────────────────────────────────────────

    def home(request, site):
        return listing(request, site, title=site.name, path="/", description=site.description,
                       schema=lambda items: seo.home(site))  # fmt: skip

    def section(request, site):
        slug = request.path_params["section"]
        sec = next((s for s in site.content.sections() if s.slug == slug), None)
        if sec is None:
            return not_found(site)

        def schema(items):
            return seo.collection(site, sec.name, sec.path, items, sec.description)

        return listing(request, site, title=sec.name, path=sec.path, intro=sec.intro, description=sec.description,
                       section=slug, schema=schema)  # fmt: skip

    def section_slash(request, site):
        return RedirectResponse(f"/{request.path_params['section']}/", status_code=301)

    def article(request, site):
        slug, wanted = request.path_params["slug"], request.path_params.get("section")
        story = site.content.story(slug)
        if story is None:
            return not_found(site)
        if story.redirect_path:
            return RedirectResponse(story.redirect_path, status_code=301)
        if story.path != request.url.path:  # moved to another section, or reached by an old address
            return RedirectResponse(story.path, status_code=301)
        related = [s for s in site.content.latest(limit=5, section=wanted) if s.id != story.id][:4] if wanted else []
        return page(
            "article.html", site, story=story, related=related, path=story.path, schema=seo.article(site, story)
        )

    def author(request, site):
        person = next((p for p in site.content.people() if p.slug == request.path_params["slug"]), None)
        if person is None:
            return not_found(site)
        return listing(request, site, title=person.name, path=person.path, description=person.bio, author=person.slug,
                       schema=lambda items: seo.profile(site, person), intro="")  # fmt: skip

    def tag(request, site):
        slug = request.path_params["slug"]
        items = [s for s in site.content.index() if not s.redirected and slug in {slugify(t) for t in s.tags}]
        if not items:
            return not_found(site)
        name = next(t for t in items[0].tags if slugify(t) == slug)
        return listing(request, site, title=name, path=f"/tag/{slug}", items=items,
                       schema=lambda shown: seo.collection(site, name, f"/tag/{slug}", shown))  # fmt: skip

    def search(request, site):
        query = " ".join((request.query_params.get("q") or "").split())[:100]
        items = site.content.search(query, limit=PAGE_SIZE) if len(query) >= 2 else []
        return page("search.html", site, title="Search", path="/search", query=query, items=items, noindex=True)

    def about(request, site):
        if not site.about:
            return not_found(site)
        return page("about.html", site, title=f"About {site.name}", path="/about", description=site.about,
                    schema=seo.about_page(site))  # fmt: skip

    def legal(request, site):
        p = next((p for p in site.content.pages() if p["slug"] == request.path_params["slug"]), None)
        if p is None:
            return not_found(site)
        return page("page.html", site, title=p.get("meta_title") or p["title"], doc=p, path=f"/legal/{p['slug']}",
                    description=p.get("meta_description") or "")  # fmt: skip

    # ── the newsletter ──────────────────────────────────────────────────────────────────────────────────────

    signups: dict[str, list[float]] = {}
    signup_lock = threading.Lock()

    def too_many(request: Request) -> bool:
        """At most SIGNUPS_PER_ADDRESS sign-ups from one network address in SIGNUP_WINDOW seconds."""
        who, now = request.client.host if request.client else "?", time.monotonic()
        with signup_lock:
            if len(signups) > 10_000:
                signups.clear()
            recent = [t for t in signups.get(who, []) if now - t < SIGNUP_WINDOW]
            signups[who] = [*recent, now]
            return len(recent) >= SIGNUPS_PER_ADDRESS

    def same_site(request: Request) -> bool:
        origin = request.headers.get("origin") or request.headers.get("referer")
        host = (request.headers.get("host") or "").lower()
        return not origin or (urlsplit(origin).netloc or "").lower() == host

    def step(site: Site, mode: str, status: int = 200, **ctx) -> HTMLResponse:
        heading, text_ = newsletter.PAGES[mode]
        try:
            return page("newsletter.html", site, status, private=True, mode=mode, heading=heading, message=text_,
                        title=heading, **ctx)  # fmt: skip
        except (directus.DirectusError, OSError):  # the menu comes from Directus: show the plain page instead
            action = f'<form method="post"><button>{heading}</button></form>' if mode.endswith("_ask") else ""
            return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>{heading}</title><h1>{heading}</h1>"
                                f"<p>{text_}</p>{action}", status_code=status,
                                headers={**SECURITY_HEADERS, "Cache-Control": "no-store"})  # fmt: skip

    def ctx_for(site: Site) -> TenantContext:
        return TenantContext(site.tenant_id, actor="system:website")

    def newsletter_page(request, site, form):
        if not site.newsletter:
            return not_found(site)
        if request.method == "POST":
            if form.get("website") or not same_site(request):  # a filled-in hidden field: a bot
                return step(site, "error", 400)
            if too_many(request):
                return step(site, "busy", 429)
            try:
                with tenant_session(sessions, ctx_for(site)) as s:
                    newsletter.subscribe(s, form.get("email", ""))
            except ValueError:
                return step(site, "form", 400, error="Enter a valid email address.", email=form.get("email", "")[:254])
            return step(site, "check")
        return step(site, "form", path="/newsletter")

    def newsletter_link(kind: str):
        def view(request, site, form):
            token = request.query_params.get("t", "")
            if request.method == "GET":  # mail scanners open links: only the button (a POST) changes anything
                return step(site, f"{kind}_ask")
            with tenant_session(sessions, ctx_for(site)) as s:
                fn = newsletter.confirm if kind == "confirm" else newsletter.unsubscribe
                ok = fn(s, store, token)
            return step(site, f"{kind}_done") if ok else step(site, "invalid", 400)

        return view

    def with_form(fn):
        async def endpoint(request: Request) -> Response:
            form: dict[str, str] = {}
            if request.method == "POST":
                raw = await request.form(max_files=0, max_fields=10)
                form = {k: str(v)[:500] for k, v in raw.items() if isinstance(v, str)}
            try:
                site = await run_in_threadpool(site_for, request)
            except NotSetUp as e:
                return HTMLResponse(f"<!doctype html><title>Not set up</title><p>{e}.</p>", status_code=404)
            return await run_in_threadpool(fn, request, site, form)

        return endpoint

    # ── files ───────────────────────────────────────────────────────────────────────────────────────────────

    def feed(request, site):
        return text(seo.rss(site, site.content.latest(limit=30)), "application/rss+xml")

    def sitemap(request, site):
        c = site.content
        return text(seo.sitemap(site, c.index(), c.sections(), c.people(), c.pages()), "application/xml")

    def news_sitemap(request, site):
        return text(seo.news_sitemap(site, site.content.index()), "application/xml", 120)

    def robots(request, site):
        return text(seo.robots(site), "text/plain")

    def llms(request, site):
        c = site.content
        return text(seo.llms_txt(site, c.index(), c.sections(), c.pages()), "text/plain; charset=utf-8")

    def indexnow_key(request, site):
        with tenant_session(sessions, TenantContext(site.tenant_id, actor="system:website")) as s:
            key = indexnow.code(s, create=False)
        if not key or request.path_params["key"] != key:
            return not_found(site)
        return text(key, "text/plain")

    def media(request, site):
        file_id = request.path_params["file"].lower()
        raw = request.query_params.get("w", "")
        width = min((w for w in WIDTHS if w >= int(raw)), default=WIDTHS[-1]) if raw.isdigit() else None
        if not _FILE.match(file_id) or not site.content.file_allowed(file_id, site.logo):
            return Response(status_code=404)
        found = site.content.file(file_id, width)
        if found is None:
            return Response(status_code=404)
        data, media_type = found
        return Response(data, media_type=media_type, headers={
            "Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})  # fmt: skip

    routes = [
        ("/robots.txt", robots), ("/sitemap.xml", sitemap), ("/news-sitemap.xml", news_sitemap),
        ("/feed.xml", feed), ("/llms.txt", llms),
        ("/{key}.txt", indexnow_key), ("/media/{file}", media), ("/search", search),
        ("/author/{slug}", author), ("/tag/{slug}", tag), ("/legal/{slug}", legal), ("/about", about),
        ("/article/{slug}", article),
        ("/", home), ("/{section}/", section), ("/{section}", section_slash), ("/{section}/{slug}", article),
    ]  # fmt: skip
    forms = [
        Route("/newsletter", with_form(newsletter_page), methods=["GET", "HEAD", "POST"]),
        Route("/newsletter/confirm", with_form(newsletter_link("confirm")), methods=["GET", "HEAD", "POST"]),
        Route("/newsletter/unsubscribe", with_form(newsletter_link("unsubscribe")), methods=["GET", "HEAD", "POST"]),
    ]
    return forms + [Route(path, handler(fn), methods=["GET", "HEAD"]) for path, fn in routes]


__all__ = ["AUTO_LABEL", "Site", "Summary", "create_routes", "text_on"]
