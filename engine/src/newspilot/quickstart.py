# SPDX-License-Identifier: AGPL-3.0-only
"""`newspilot quickstart`: set up a working site in one step.

1. **The site** (created if it does not exist yet): its name, language and time zone, and optionally the website's
   domain. Without a domain, the site is shown for any address when NEWSPILOT_SITE names it (local testing).
2. **The first admin** of the admin panel (skipped if that email can already sign in).
3. **Directus:** the layout and a demo author are added (`newspilot directus setup`). Then NewsPilot AI's own
   Directus user is created, with only the permissions the engine needs (directus.ENGINE_PERMISSIONS), and its
   static token is stored encrypted. The admin sign-in is used for this only, and never stored. Categories and
   authors are then read from Directus.
4. **AI keys** (optional): OpenRouter and Exa, stored encrypted for this site. They can be added later in the admin
   panel instead.

Running it again is safe: what exists is kept. NewsPilot AI's Directus token is replaced with a new one.
The rest of the first-run questions (what the site covers, its look and its categories) are asked by the admin
panel's setup wizard on the first sign-in.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import directus, settings
from newspilot.admin import auth
from newspilot.db.models import PanelUser, Tenant
from newspilot.llm.keys import secret_name
from newspilot.secret_store import SecretStore, SecretValue
from newspilot.tenancy import TenantContext, create_tenant, tenant_id_for_slug, tenant_session


@dataclass
class Answers:
    slug: str
    name: str
    language: str
    timezone: str
    admin_email: str
    admin_name: str
    admin_password: SecretValue | None  # None when that person can already sign in
    directus_url: str
    directus_email: str
    directus_password: SecretValue
    domain: str | None = None
    openrouter_key: SecretValue | None = None
    exa_key: SecretValue | None = None


def engine_email(slug: str) -> str:
    """The Directus account NewsPilot AI works as, for this site. It receives no mail; it only names the account."""
    return f"newspilot-ai+{slug}@example.com"


def admin_exists(sessions: sessionmaker[Session], slug: str, email: str) -> bool:
    tenant_id = tenant_id_for_slug(sessions, slug)
    if tenant_id is None:
        return False
    with tenant_session(sessions, TenantContext(tenant_id, actor="system:quickstart")) as s:
        return s.scalar(select(PanelUser.id).where(PanelUser.email == auth.normalize_email(email))) is not None


def run(sessions: sessionmaker[Session], a: Answers, *, actor: str, store: SecretStore, client_factory=None,
        login: Callable = directus.login, say: Callable[[str], None] = print) -> uuid.UUID:  # fmt: skip
    tenant_id = tenant_id_for_slug(sessions, a.slug)
    if tenant_id is None:
        tenant_id = create_tenant(sessions, a.slug, a.name)
        say(f"Created the site {a.slug} ({a.name}).")
    else:
        say(f"The site {a.slug} exists already; keeping it.")
    ctx = TenantContext(tenant_id, actor=actor)
    with tenant_session(sessions, ctx) as s:
        tenant = s.get(Tenant, tenant_id)
        tenant.name = a.name
        tenant.publisher_name = tenant.publisher_name or a.name
        if a.domain:
            tenant.domain = a.domain
        settings.put(s, "site.language", a.language)
        settings.put(s, "site.timezone", a.timezone)
        known = s.scalar(select(PanelUser.id).where(PanelUser.email == auth.normalize_email(a.admin_email)))
        if a.admin_password is not None and known is None:
            auth.add_user(s, a.admin_email, a.admin_name, a.admin_password.reveal(), "admin")
            say(f"Added {a.admin_email} as an admin of the admin panel.")
        else:
            say(f"{a.admin_email} can already sign in; leaving their account as it is.")
        for provider, value in (("openrouter", a.openrouter_key), ("exa", a.exa_key)):
            if value is not None:
                store.put(s, secret_name(provider), value.reveal())
                say(f"Stored the {provider} key (encrypted).")
        settings.put(s, directus.URL_SETTING, a.directus_url)

    admin_token = login(a.directus_url, a.directus_email, a.directus_password)
    for step in directus.setup(sessions, ctx, admin_token, apply=True, client_factory=client_factory, store=store):
        say(f"Directus: {step}.")
    factory = client_factory or directus.DirectusClient
    token = directus.engine_user(factory(a.directus_url, admin_token), engine_email(a.slug))
    with tenant_session(sessions, ctx) as s:
        store.put(s, directus.ACCESS_KEY_NAME, token.reveal())
    say(f"Directus: NewsPilot AI works as its own user ({engine_email(a.slug)}), with only the access it needs. "
        "Its token is stored encrypted.")  # fmt: skip
    result = directus.sync(sessions, ctx, factory(a.directus_url, token))
    if result.errors:
        raise directus.DirectusError(0, "; ".join(result.errors))
    say(f"Directus: read {result.categories} categories and {result.authors} authors.")
    return tenant_id
