# SPDX-License-Identifier: AGPL-3.0-only
"""One-user database mode (NEWSPILOT_SINGLE_DB_USER=1), for hosts that give a single database user."""

from __future__ import annotations

import secrets

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from newspilot import config, migrations, settings
from newspilot.db import TenantSetting, make_engine, make_session_factory
from newspilot.tenancy import TenantContext, create_tenant, tenant_session
from tests.conftest import ADMIN_URL


@pytest.fixture
def single_user_db(monkeypatch):
    """A fresh database owned by one ordinary (not superuser) user, as on Heroku."""
    if not ADMIN_URL:
        pytest.skip("NEWSPILOT_TEST_ADMIN_URL is not set")
    run = secrets.token_hex(4)
    user, db, pw = f"np_single_{run}", f"np_single_{run}", secrets.token_hex(16)
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE ROLE {user} LOGIN PASSWORD '{pw}' NOSUPERUSER NOBYPASSRLS"))
        c.execute(text(f"CREATE DATABASE {db} OWNER {user}"))
    url = make_url(ADMIN_URL).set(database=db, username=user, password=pw).render_as_string(hide_password=False)
    monkeypatch.setenv("NEWSPILOT_SINGLE_DB_USER", "1")
    monkeypatch.setenv("NEWSPILOT_DATABASE_URL", url)
    monkeypatch.delenv("NEWSPILOT_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.delenv("NEWSPILOT_APP_ROLE", raising=False)
    yield url
    with admin.connect() as c:
        c.execute(text(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)"))
        c.execute(text(f"DROP ROLE IF EXISTS {user}"))
    admin.dispose()


def test_one_user_migrates_and_still_keeps_sites_apart(single_user_db):
    assert config.migration_database_url() == single_user_db and config.app_role().startswith("np_single_")
    migrations.upgrade()  # as the one user, granting to itself
    engine = make_engine(single_user_db)
    sessions = make_session_factory(engine)
    a, b = create_tenant(sessions, "site-a", "A"), create_tenant(sessions, "site-b", "B")
    with tenant_session(sessions, TenantContext(a, actor="cli:test")) as s:
        settings.put(s, "site.audience", "only for A")
    with tenant_session(sessions, TenantContext(b, actor="cli:test")) as s:
        assert s.scalars(select(TenantSetting)).all() == []  # row-level security applies even to the table owner
    with engine.connect() as c:  # and with no site chosen, nothing at all
        assert c.execute(text("SELECT count(*) FROM tenant_settings")).scalar_one() == 0
    from newspilot.db import Tenant

    with tenant_session(sessions, TenantContext(b, actor="cli:test")) as s:  # inside a site: only its own row
        assert [t.slug for t in s.scalars(select(Tenant))] == ["site-b"]
    engine.dispose()


def test_one_user_mode_refuses_a_superuser(monkeypatch):
    if not ADMIN_URL:
        pytest.skip("NEWSPILOT_TEST_ADMIN_URL is not set")
    monkeypatch.setenv("NEWSPILOT_SINGLE_DB_USER", "1")
    engine = create_engine(ADMIN_URL)
    with engine.connect() as c, pytest.raises(config.ConfigError, match="superuser"):
        config.check_single_user(c)
    engine.dispose()


def test_hosts_database_url_is_used_in_one_user_mode(monkeypatch):
    monkeypatch.setenv("NEWSPILOT_SINGLE_DB_USER", "1")
    monkeypatch.delenv("NEWSPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgres://u1abc:pw@db.example.org:5432/d1")
    assert config.database_url() == config.migration_database_url() == "postgres://u1abc:pw@db.example.org:5432/d1"
    assert config.app_role() == "u1abc"
    monkeypatch.delenv("NEWSPILOT_SINGLE_DB_USER")
    with pytest.raises(config.ConfigError):  # two-user mode never falls back to DATABASE_URL
        config.database_url()


def test_a_repeated_command_name_is_ignored(capsys):
    from newspilot.cli import main

    main(["newspilot", "secret", "new-master-key"])
    assert len(capsys.readouterr().out.strip()) == 43
