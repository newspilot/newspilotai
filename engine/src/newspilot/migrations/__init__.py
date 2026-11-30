# SPDX-License-Identifier: AGPL-3.0-only
"""Alembic migrations for the engine's schema. Run them with `newspilot db upgrade`."""

from __future__ import annotations

from alembic import command
from alembic.config import Config


def alembic_config(database_url: str | None = None, app_role: str | None = None) -> Config:
    from newspilot import config

    cfg = Config()
    cfg.attributes["single_user"] = config.single_user()
    cfg.set_main_option("script_location", "newspilot:migrations")
    if database_url:
        cfg.attributes["database_url"] = database_url
    if app_role:
        cfg.attributes["app_role"] = app_role
    return cfg


def upgrade(database_url: str | None = None, app_role: str | None = None, revision: str = "head") -> None:
    from newspilot import config

    if config.single_user() and database_url is None:
        from newspilot.db.engine import make_engine

        engine = make_engine(config.migration_database_url())
        with engine.connect() as c:
            config.check_single_user(c)
        engine.dispose()
    command.upgrade(alembic_config(database_url, app_role), revision)
