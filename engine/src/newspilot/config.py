# SPDX-License-Identifier: AGPL-3.0-only
"""Runtime configuration, read from environment variables.

Only connection details and the master key come from the environment. Everything else about a site lives in
the database (tenant settings and tenant secrets).

  NEWSPILOT_DATABASE_URL            the application's connection: a NON-owner role (row-level security applies)
  NEWSPILOT_MIGRATION_DATABASE_URL  the owner role that runs migrations (never used by the running app)
  NEWSPILOT_APP_ROLE                name of the application role that migrations grant to (default newspilot_app)
  NEWSPILOT_SINGLE_DB_USER          1 = one database user for both (hosts that allow only one, such as Heroku; see
                                    docs/deploy.md). Row-level security still separates sites; one layer is lost
  NEWSPILOT_MASTER_KEY              32-byte key (hex or base64) that wraps each tenant's data key (see secrets.py)
  NEWSPILOT_MASTER_KEY_ID           a label for that key, stored with each wrapped data key (default local-1)
"""

from __future__ import annotations

import os
import re

DEFAULT_APP_ROLE = "newspilot_app"
_ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class ConfigError(RuntimeError):
    """A required setting is missing or malformed."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def single_user() -> bool:
    """One database user runs migrations and the application (NEWSPILOT_SINGLE_DB_USER=1)."""
    return os.environ.get("NEWSPILOT_SINGLE_DB_USER", "").strip() == "1"


def database_url() -> str:
    # In one-user mode, the host's own DATABASE_URL (Heroku, Render) is used if NEWSPILOT_DATABASE_URL is not set.
    if single_user() and not os.environ.get("NEWSPILOT_DATABASE_URL", "").strip() and os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"].strip()
    return _required("NEWSPILOT_DATABASE_URL")


def migration_database_url() -> str:
    if single_user():
        return database_url()
    return _required("NEWSPILOT_MIGRATION_DATABASE_URL")


def app_role() -> str:
    if single_user():  # migrations grant to the same user they run as
        from sqlalchemy.engine import make_url

        from newspilot.db.engine import normalize_url

        return validate_role_name(make_url(normalize_url(database_url())).username or "")
    return validate_role_name(os.environ.get("NEWSPILOT_APP_ROLE", "").strip() or DEFAULT_APP_ROLE)


def check_single_user(connection) -> None:
    """In one-user mode the user must not be a superuser or bypass row-level security: then nothing would keep sites
    apart. Refuses to go on if it does."""
    from sqlalchemy import text

    unsafe = connection.execute(
        text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")
    ).scalar_one()
    if unsafe:
        raise ConfigError(
            "NEWSPILOT_SINGLE_DB_USER is set, but the database user is a superuser or bypasses row-level security, "
            "so sites would not be kept apart. Use a limited user, or two users (see docs/deploy.md)."
        )


def validate_role_name(name: str) -> str:
    """Role names end up in GRANT statements, so only plain lower-case identifiers are accepted."""
    if not _ROLE_NAME.match(name):
        raise ConfigError(f"invalid PostgreSQL role name {name!r} (use lower-case letters, digits and _)")
    return name
