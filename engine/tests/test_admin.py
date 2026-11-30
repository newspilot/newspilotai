# SPDX-License-Identifier: AGPL-3.0-only
"""The admin panel: signing in, who may do what, the chosen settings, and that changes are recorded as the person."""

from __future__ import annotations

import dataclasses
import re

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from newspilot import categories, directus, leads, publish_mode, settings, settings_registry
from newspilot.admin import auth
from newspilot.admin.app import ON_OTHER_PAGES, SETTINGS_PAGES, SETUP_DONE, panel_keys
from newspilot.db import AuditEntry, Lead, PanelSession, Tenant, TenantSecret
from newspilot.secret_store import SecretStore
from newspilot.tenancy import tenant_session
from newspilot.web import create_app

HOST, OTHER = "admin.example.org", "other-admin.example.org"
FAKE_DIRECTUS, FAKE_OPENROUTER = "directus-access-value-123", "or-site-value-123456"
ADMIN_PW, EDITOR_PW = "correct horse battery", "editor password 1"


@pytest.fixture
def panel(sessions, two_tenants, keys):
    auth.LIMITER._fails.clear()
    store = SecretStore(keys)
    for ctx, host in ((two_tenants[0], HOST), (two_tenants[1], OTHER)):
        with tenant_session(sessions, dataclasses.replace(ctx, actor="cli:owner")) as s:
            s.get(Tenant, ctx.tenant_id).domain = host
            auth.add_user(s, "ada@example.org", "Ada Admin", ADMIN_PW, "admin")
            settings.put(s, SETUP_DONE, True)  # the wizard has its own test
            if ctx is two_tenants[0]:
                auth.add_user(s, "ed@example.org", "Ed Editor", EDITOR_PW, "editor")
    client = TestClient(create_app(sessions, store=store), base_url=f"https://{HOST}")

    def login(email="ada@example.org", password=ADMIN_PW, host=HOST):
        client.cookies.clear()
        return client.post("/admin/login", data={"email": email, "password": password}, headers={"host": host},
                           follow_redirects=False)  # fmt: skip

    def csrf(path="/admin/publishing", host=HOST):
        page = client.get(path, headers={"host": host})
        return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    def post(path, data, *, host=HOST, with_csrf=True, **kw):
        if with_csrf:
            data = {"csrf": csrf(path, host), **data}
        return client.post(
            path, data=data, headers={"host": host, **kw.pop("headers", {})}, follow_redirects=False, **kw
        )

    yield dataclasses.make_dataclass("Panel", ["client", "login", "csrf", "post", "ctx", "store"])(
        client, login, csrf, post, two_tenants[0], store
    )
    for ctx in two_tenants:
        with tenant_session(sessions, ctx) as s:
            s.get(Tenant, ctx.tenant_id).domain = None


@pytest.mark.usefixtures("database")
def test_signing_in(panel, sessions):
    assert (
        panel.client.get("/admin", headers={"host": HOST}, follow_redirects=False)
        .headers["location"]
        .startswith("/admin/login")
    )
    wrong = panel.login(password="not the password")
    unknown = panel.login(email="nobody@example.org")
    assert wrong.status_code == unknown.status_code == 401
    assert "the email or password is not right" in wrong.text and "the email or password is not right" in unknown.text

    ok = panel.login()
    cookie = ok.headers["set-cookie"]
    assert ok.status_code == 303 and "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/admin" in cookie
    assert "Secure" in cookie
    token = re.search(r"np_admin=([^;]+)", cookie).group(1)
    with tenant_session(sessions, panel.ctx) as s:
        stored = [row.token_hash for row in s.scalars(select(PanelSession))]
    assert token not in stored and len(stored) == 1  # only a hash is kept
    page = panel.client.get("/admin", headers={"host": HOST})
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "script-src 'none'" in page.headers["content-security-policy"]


@pytest.mark.usefixtures("database")
def test_a_session_works_only_on_its_own_site(panel):
    panel.login()
    other = panel.client.get("/admin", headers={"host": OTHER}, follow_redirects=False)
    assert other.status_code == 303 and other.headers["location"].startswith("/admin/login")


@pytest.mark.usefixtures("database")
def test_too_many_wrong_passwords_are_stopped(panel):
    for _ in range(auth.MAX_FAILURES):
        panel.login(password="wrong password!")
    assert "too many attempts" in panel.login().text  # even the right password waits now


@pytest.mark.usefixtures("database")
def test_changes_need_the_forms_token_and_the_same_site(panel, sessions):
    panel.login()
    assert (
        panel.post("/admin/publishing", {"card": "ideas", "leads.min_score": "8"}, with_csrf=False).status_code == 403
    )
    token = panel.csrf()
    headers = {"host": HOST, "origin": "https://evil.example"}
    data = {"csrf": token, "card": "ideas", "leads.min_score": "8"}
    forged = panel.client.post("/admin/publishing", data=data, headers=headers, follow_redirects=False)
    assert forged.status_code == 403
    with tenant_session(sessions, panel.ctx) as s:
        assert settings.get(s, "leads.min_score") == 6


@pytest.mark.usefixtures("database")
def test_editors_cannot_open_admin_pages(panel):
    panel.login("ed@example.org", EDITOR_PW)
    for path in (
        *SETTINGS_PAGES,
        "/admin/connections",
        "/admin/keys",
        "/admin/models",
        "/admin/people",
        "/admin/setup",
    ):
        assert panel.client.get(path, headers={"host": HOST}).status_code == 403
    for path in ("/admin", "/admin/ideas", "/admin/sources", "/admin/categories"):
        assert panel.client.get(path, headers={"host": HOST}).status_code == 200


@pytest.mark.usefixtures("database")
def test_settings_are_the_chosen_ones_and_saved_as_the_person(panel, sessions):
    panel.login()
    shown = set()
    for path in SETTINGS_PAGES:
        page = panel.client.get(path, headers={"host": HOST}).text
        shown |= set(re.findall(r'name="([a-z_]+\.[a-z_.]+)"', page))
        assert "site.house_style" not in page and "leads.daily_ideas" not in page
        for word in ("Search Console", "Telegram", "Analytics"):
            assert word.lower() not in page.lower()
    assert shown == panel_keys() - {"website.logo", "website.accent"}  # those two are the logo upload and colours

    r = panel.post("/admin/publishing", {"card": "schedule", "publish_mode": "auto", "publish.min_gap_minutes": "30",
                                         "publish.daily_limit": ""})  # fmt: skip
    assert r.status_code == 303 and r.headers["location"].endswith("saved=schedule")
    panel.post("/admin/publishing", {"card": "ideas", "leads.min_score": "8", "slack.post_every_minutes": ""})
    panel.post("/admin/publishing", {"card": "links", "links.internal": "0", "links.max_internal": "3"})
    with tenant_session(sessions, panel.ctx) as s:
        assert settings.get(s, "leads.min_score") == 8 and settings.get(s, "links.internal") is False
        assert publish_mode.site_mode(s) == "auto" and settings.get(s, "publish.min_gap_minutes") == 30
        actors = {a.actor for a in s.scalars(select(AuditEntry).where(AuditEntry.action.like("setting%")))}
    panel_actors = actors - {"cli:owner"}  # the fixture's own setup
    assert panel_actors and all(a.startswith("user:panel:") for a in panel_actors)

    bad = panel.post("/admin/publishing", {"card": "ideas", "leads.min_score": "99"})
    assert bad.status_code == 200 and "leads.min_score" in bad.text and 'role="alert"' in bad.text
    with tenant_session(sessions, panel.ctx) as s:
        assert settings.get(s, "leads.min_score") == 8  # nothing saved from the refused form


@pytest.mark.usefixtures("database")
def test_site_details_colours_and_font(panel, sessions):
    panel.login()
    details = {
        "name": "River Times",
        "site.language": "en",
        "site.timezone": "Asia/Kolkata",
        "publisher_name": "River Media Ltd",
        "publisher_contact": "desk@example.org",
    }
    panel.post("/admin/site", {"card": "site", **details})
    panel.post("/admin/site", {"card": "about", "site.audience": "Local news for the river towns.",
                               "site.about": "Independent local news since 2026."})  # fmt: skip
    panel.post("/admin/site", {"card": "look", "palette": "#b3261e", "website.font": "classic"})
    with tenant_session(sessions, panel.ctx) as s:
        tenant = s.get(Tenant, panel.ctx.tenant_id)
        assert (tenant.name, tenant.publisher_name, tenant.publisher_contact) == (
            "River Times",
            "River Media Ltd",
            "desk@example.org",
        )
        assert settings.get(s, "site.about") == "Independent local news since 2026."
        assert settings.get(s, "site.timezone") == "Asia/Kolkata"
        assert settings.get(s, "website.accent") == "#b3261e" and settings.get(s, "website.font") == "classic"
    panel.post(
        "/admin/site", {"card": "look", "palette": "custom", "accent_custom": "#123456", "website.font": "modern"}
    )
    bad = panel.post("/admin/site", {"card": "look", "palette": "custom", "accent_custom": "red", "website.font": "x"})
    assert 'role="alert"' in bad.text
    assert "needs a name" in panel.post("/admin/site", {"card": "site", "name": "", "site.language": "en"}).text
    with tenant_session(sessions, panel.ctx) as s:
        assert settings.get(s, "website.accent") == "#123456" and settings.get(s, "website.font") == "modern"


@pytest.mark.usefixtures("database")
def test_a_logo_must_be_a_real_image_and_needs_directus(panel):
    panel.login()
    token = panel.csrf("/admin/site")
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    r = panel.client.post("/admin/site", data={"csrf": token, "card": "look", "palette": "#1a56db"},
                          files={"logo": ("logo.svg", svg, "image/svg+xml")}, headers={"host": HOST})  # fmt: skip
    assert "PNG, JPEG or WebP" in r.text
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR\x00\x00\x01\x90\x00\x00\x00\x64" + b"\x00" * 20
    r = panel.client.post("/admin/site", data={"csrf": token, "card": "look", "palette": "#1a56db"},
                          files={"logo": ("logo.png", png, "image/png")}, headers={"host": HOST})  # fmt: skip
    assert "Connect Directus first" in r.text


@pytest.mark.usefixtures("database")
def test_the_setup_wizard_runs_once_and_can_be_skipped(panel, sessions):
    with tenant_session(sessions, panel.ctx) as s:
        settings.put(s, SETUP_DONE, None)
    panel.login()
    first = panel.client.get("/admin", headers={"host": HOST}, follow_redirects=False)
    assert first.headers["location"] == "/admin/setup"
    page = panel.client.get("/admin/setup", headers={"host": HOST}).text
    assert "Set up your site" in page and "Site name" in page and "Publisher" in page
    r = panel.post("/admin/setup?step=site", {"go": "save", "name": "Riverside Post", "site.language": "en",
                                              "publisher_name": "", "publisher_contact": ""})  # fmt: skip
    assert r.headers["location"] == "/admin/setup?step=about"
    r = panel.post("/admin/setup?step=about", {"go": "skip"})
    assert r.headers["location"] == "/admin/setup?step=directus"
    r = panel.post("/admin/setup?step=directus", {"go": "finish_later"})
    assert r.headers["location"] == "/admin"
    assert panel.client.get("/admin", headers={"host": HOST}, follow_redirects=False).status_code == 200
    with tenant_session(sessions, panel.ctx) as s:
        assert s.get(Tenant, panel.ctx.tenant_id).name == "Riverside Post" and settings.get(s, SETUP_DONE) is True


@pytest.mark.usefixtures("database")
def test_categories_are_created_in_directus(panel, sessions, monkeypatch):
    from tests.test_directus import FakeDirectus

    cms = FakeDirectus({})
    monkeypatch.setattr(directus, "DirectusClient", cms)
    panel.login()
    panel.post("/admin/connections", {"action": "directus", "url": "https://cms.example.org", "token": FAKE_DIRECTUS})
    panel.post("/admin/setup?step=categories", {"go": "save", "categories": "Politics: elections and policy\nSport"})
    assert {c["slug"] for c in cms.data["Categories"].values()} == {"politics", "sport"}
    panel.post("/admin/categories", {"action": "add_category", "name": "Business", "description": "Jobs"})
    with tenant_session(sessions, panel.ctx) as s:
        names = {c.slug: c.description for c in categories.all_active(s)}
    assert names == {"politics": "elections and policy", "sport": None, "business": "Jobs"}


def test_every_panel_setting_has_a_place():
    placed = panel_keys() | ON_OTHER_PAGES
    for d in settings_registry._DEFS:
        if d.panel and not d.key.startswith("models."):
            assert d.key in placed, d.key
        if not d.panel:
            assert d.key not in placed


@pytest.mark.usefixtures("database")
def test_story_ideas_can_be_decided_in_the_panel(panel, sessions):
    with tenant_session(sessions, dataclasses.replace(panel.ctx, actor="system:setup")) as s:
        cat = categories.upsert(s, slug="city", name="City")
        lead, _ = leads.get_or_create(s, source_url="https://n.example/a", title="Bridge opens", score=8)
        leads.set_status(s, lead.id, "shortlisted")
    panel.login("ed@example.org", EDITOR_PW)
    assert "Bridge opens" in panel.client.get("/admin/ideas", headers={"host": HOST}).text
    refused = panel.post(
        "/admin/ideas",
        {"lead": str(lead.id), "decision": "approve"},
    )
    assert "Choose a category first" in refused.text
    panel.post("/admin/ideas", {"lead": str(lead.id), "decision": "urgent", "category": str(cat.id)})
    with tenant_session(sessions, panel.ctx) as s:
        row = s.get(Lead, lead.id)
    assert row.status == "approved" and row.urgent and row.approved_by.startswith("user:panel:")


@pytest.mark.usefixtures("database")
def test_keys_are_saved_but_never_shown(panel, sessions):
    panel.login()
    panel.post("/admin/connections", {"action": "directus", "url": "https://cms.example.org",
                                      "token": FAKE_DIRECTUS})  # fmt: skip
    panel.post("/admin/keys", {"provider": "openrouter", "key": FAKE_OPENROUTER})
    for path in ("/admin/connections", "/admin/keys"):
        page = panel.client.get(path, headers={"host": HOST}).text
        assert FAKE_DIRECTUS not in page and FAKE_OPENROUTER not in page
        assert "saved" in page
    with tenant_session(sessions, panel.ctx) as s:
        assert settings.get(s, directus.URL_SETTING) == "https://cms.example.org"
        names = {r.name for r in s.scalars(select(TenantSecret))}
        assert panel.store.get(s, "openrouter.api_key").reveal() == FAKE_OPENROUTER
    assert {"directus.token", "openrouter.api_key"} <= names
    assert "not a model name" in panel.post("/admin/models", {"model.draft": "no spaces allowed"}).text


@pytest.mark.usefixtures("database")
def test_people_and_passwords(panel, sessions):
    panel.login()
    assert (
        "a site needs at least one admin"
        in panel.post(
            "/admin/people", {"action": "role", "user": _id(sessions, panel, "ada@example.org"), "role": "editor"}
        ).text
    )  # noqa: E501
    assert "at least 12" in panel.post("/admin/people", {"action": "add", "name": "Short", "email": "s@example.org",
                                                         "role": "editor", "password": "short"}).text  # fmt: skip
    panel.post("/admin/people", {"action": "disable", "user": _id(sessions, panel, "ed@example.org")})
    assert panel.login("ed@example.org", EDITOR_PW).status_code == 401  # turned off

    panel.login()
    assert "not right" in panel.post("/admin/account", {"current": "wrong", "new": "a brand new password"}).text
    r = panel.post("/admin/account", {"current": ADMIN_PW, "new": "a brand new password"})
    assert r.headers["location"] == "/admin/login"
    assert panel.client.get("/admin", headers={"host": HOST}, follow_redirects=False).status_code == 303
    assert panel.login(password="a brand new password").status_code == 303


def _id(sessions, panel, email):
    from newspilot.db import PanelUser

    with tenant_session(sessions, panel.ctx) as s:
        return str(s.scalars(select(PanelUser).where(PanelUser.email == email)).one().id)


def test_passwords_are_hashed_with_salt():
    a, b = auth.hash_password("same password!!"), auth.hash_password("same password!!")
    assert a != b and a.startswith("scrypt$") and "same password" not in a
    assert auth.verify_password("same password!!", a) and not auth.verify_password("other password", a)
    assert not auth.verify_password("x", "not-a-hash")
