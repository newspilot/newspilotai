# SPDX-License-Identifier: AGPL-3.0-only
"""`newspilot quickstart`: one step from nothing to a site, its admin and its Directus, with NewsPilot AI's own
Directus user getting only the access it needs. The Directus admin's sign-in is never stored."""

from __future__ import annotations

import itertools
import uuid

import pytest
from sqlalchemy import select

from newspilot import directus, directus_schema, quickstart, settings
from newspilot.admin import auth
from newspilot.db import Tenant, TenantSecret
from newspilot.secret_store import SecretStore, SecretValue
from newspilot.tenancy import TenantContext, tenant_id_for_slug, tenant_session
from tests.test_directus import FakeDirectus

ADMIN_SESSION = "directus-admin-session-value"
SLUG = "quick"
PASSWORD = "a long admin password"


class FakeAccess(FakeDirectus):
    """Directus with its access-control endpoints: policies, permissions, roles, the role-policy links and users."""

    def __init__(self):
        super().__init__({})
        self.policies, self.permissions, self.roles, self.access, self.users = [], [], [], [], []
        self.tokens_seen, self._ids = [], itertools.count(1)

    def __call__(self, url, token):
        self.tokens_seen.append(token.reveal())
        return self

    def request(self, method, path, *, params=None, json=None):
        params = params or {}
        table = {"/policies": self.policies, "/roles": self.roles, "/users": self.users, "/access": self.access,
                 "/permissions": self.permissions}.get(path)  # fmt: skip
        if table is None and path.startswith("/users/") and method == "PATCH":
            user = next(u for u in self.users if u["id"] == path.split("/")[2])
            user.update(json)
            return user
        if table is None:
            return super().request(method, path, params=params, json=json)
        if method == "GET":
            rows = table
            for key, value in params.items():
                if key.startswith("filter["):
                    field = key[len("filter[") : key.index("]")]
                    rows = [r for r in rows if str(r.get(field)) == str(value)]
            return [dict(r) for r in rows]
        added = [{"id": f"id-{next(self._ids)}", **row} for row in (json if isinstance(json, list) else [json])]
        if path == "/roles":
            for row in added:
                self.access.extend({"role": row["id"], **link} for link in row.pop("policies", []))
        table.extend(added)
        return added if isinstance(json, list) else added[0]


def _answers(**kw):
    base = dict(
        slug=SLUG, name="Quick News", language="en", timezone="Asia/Kolkata", admin_email="ada@example.org",
        admin_name="Ada Admin", admin_password=SecretValue(PASSWORD), directus_url="https://cms.example.org",
        directus_email="admin@example.org", directus_password=SecretValue("directus-admin-password"),
    )  # fmt: skip
    return quickstart.Answers(**{**base, **kw})


def _login(url, email, password):
    assert (url, email, password.reveal()) == (
        "https://cms.example.org",
        "admin@example.org",
        "directus-admin-password",
    )
    return SecretValue(ADMIN_SESSION)


@pytest.fixture
def run(sessions, keys, monkeypatch):
    monkeypatch.setattr(f"{__name__}.SLUG", f"quick-{uuid.uuid4().hex[:8]}")  # a new site for each test
    store, cms, said = SecretStore(keys), FakeAccess(), []

    def go(**kw):
        return quickstart.run(sessions, _answers(**kw), actor="cli:test", store=store, client_factory=cms,
                              login=_login, say=said.append)  # fmt: skip

    go.store, go.cms, go.said = store, cms, said
    return go


def _ctx(sessions):
    return TenantContext(tenant_id_for_slug(sessions, SLUG), actor="cli:test")


@pytest.mark.usefixtures("database")
def test_one_step_sets_up_the_site_its_admin_and_directus(sessions, run):
    tenant_id = run()
    assert auth.sign_in(sessions, tenant_id, "ada@example.org", PASSWORD, "127.0.0.1")
    with tenant_session(sessions, _ctx(sessions)) as s:
        assert s.get(Tenant, tenant_id).name == "Quick News"
        assert settings.get(s, "site.timezone") == "Asia/Kolkata" and settings.get(s, "site.language") == "en"
        assert settings.get(s, directus.URL_SETTING) == "https://cms.example.org"
        assert [r.name for r in s.scalars(select(TenantSecret))] == [directus.ACCESS_KEY_NAME]  # no admin sign-in
        engine_token = run.store.get(s, directus.ACCESS_KEY_NAME).reveal()
    assert set(run.cms.layout) >= {directus_schema.ARTICLES, directus_schema.CATEGORIES}  # the layout was added
    (user,) = run.cms.users
    assert user["email"] == quickstart.engine_email(SLUG) and user["token"] == engine_token != ADMIN_SESSION
    granted = {(p["collection"], p["action"]) for p in run.cms.permissions}
    assert granted == {(c, a) for c, actions in directus.ENGINE_PERMISSIONS.items() for a in actions}
    assert not any(a == "delete" for _, a in granted) and not any(c in ("directus_users", "directus_roles")
                                                                 for c, _ in granted)  # fmt: skip
    (policy,) = run.cms.policies
    assert policy["admin_access"] is False and policy["app_access"] is False
    assert run.cms.tokens_seen[-1] == engine_token  # categories and authors are read as NewsPilot AI, not the admin
    assert not any(ADMIN_SESSION in line or PASSWORD in line for line in run.said)


@pytest.mark.usefixtures("database")
def test_running_it_again_keeps_what_exists(sessions, run):
    run()
    with tenant_session(sessions, _ctx(sessions)) as s:
        first = run.store.get(s, directus.ACCESS_KEY_NAME).reveal()
    run(admin_password=None, name="Quick News Daily")
    assert len(run.cms.users) == len(run.cms.roles) == len(run.cms.policies) == len(run.cms.access) == 1
    assert len(run.cms.permissions) == sum(len(a) for a in directus.ENGINE_PERMISSIONS.values())
    with tenant_session(sessions, _ctx(sessions)) as s:
        second = run.store.get(s, directus.ACCESS_KEY_NAME).reveal()
        assert s.get(Tenant, s.info["tenant_context"].tenant_id).name == "Quick News Daily"
    assert second != first and run.cms.users[0]["token"] == second  # a new token; the old one no longer works
    assert quickstart.admin_exists(sessions, SLUG, "ADA@example.org")
    run(admin_password=SecretValue("a different password"))  # an existing account is never changed
    assert auth.sign_in(sessions, _ctx(sessions).tenant_id, "ada@example.org", PASSWORD, "127.0.0.1")
    with pytest.raises(auth.AuthError):
        auth.sign_in(sessions, _ctx(sessions).tenant_id, "ada@example.org", "a different password", "127.0.0.1")


@pytest.mark.usefixtures("database")
def test_a_wrong_directus_sign_in_stores_no_token(sessions, run, keys):
    def refuse(url, email, password):
        raise directus.DirectusError(401, "Directus did not accept that admin email and password")

    with pytest.raises(directus.DirectusError):
        quickstart.run(sessions, _answers(), actor="cli:test", store=SecretStore(keys), client_factory=run.cms,
                       login=refuse, say=lambda line: None)  # fmt: skip
    with tenant_session(sessions, _ctx(sessions)) as s:
        assert s.scalar(select(TenantSecret.name)) is None
    assert run.cms.users == []


def test_the_command_without_a_terminal(monkeypatch, capsys):
    from newspilot import cli

    seen = {}
    monkeypatch.setattr(cli, "_sessions", lambda: None)
    monkeypatch.setattr(cli, "SecretStore", lambda provider: None)
    monkeypatch.setattr(cli.LocalKeyProvider, "from_env", staticmethod(lambda: None))
    monkeypatch.setattr(quickstart, "admin_exists", lambda *a: False)
    monkeypatch.setattr(quickstart, "run", lambda sessions, answers, **kw: seen.update(answers=answers))
    monkeypatch.delenv("NEWSPILOT_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("NEWSPILOT_SITE", "local-site")
    monkeypatch.setenv("DIRECTUS_ADMIN_PASSWORD", "from-the-environment")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    base = ["quickstart", "--admin-email", "ada@example.org", "--directus-url", "http://directus:8055",
            "--directus-admin-email", "admin@example.org", "--no-keys"]  # fmt: skip
    cli.main(base)
    a, out = seen["answers"], capsys.readouterr().out
    assert (a.slug, a.timezone, a.domain, a.directus_password.reveal()) == ("local-site", "UTC", None,
                                                                            "from-the-environment")  # fmt: skip
    assert len(a.admin_password.reveal()) >= auth.MIN_PASSWORD and out.count(a.admin_password.reveal()) == 1
    assert "from-the-environment" not in out and "NEWSPILOT_SITE" not in out  # already set: no hint needed
    for bad, why in ((["--timezone", "Mars/Olympus"], "not a time zone"),
                     (["--domain", "https://news.example.com"], "host name only")):  # fmt: skip
        with pytest.raises(SystemExit, match=why):
            cli.main(base + bad)
