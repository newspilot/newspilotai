# SPDX-License-Identifier: AGPL-3.0-only
"""Which API key pays for a call: the site's own key if it has one ("tenant", bring-your-own-key), else the
installation's key ("platform").

- Site keys are tenant secrets named "<provider>.api_key" (for example "openrouter.api_key"), stored encrypted.
- The installation's key comes from the environment: NEWSPILOT_<PROVIDER>_API_KEY (for example
  NEWSPILOT_OPENROUTER_API_KEY).

A site key that the provider rejects is marked "invalid", and the engine stops using it until it is replaced. It
does not quietly fall back to the installation's key: that would charge the wrong account.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.orm import Session

from newspilot.db.models import TenantSecret
from newspilot.secret_store import LocalKeyProvider, SecretStore, SecretValue
from newspilot.tenancy import current_context


class MissingKeyError(RuntimeError):
    """No usable key for a provider."""


@dataclass(frozen=True)
class ResolvedKey:
    value: SecretValue
    source: str  # "tenant" or "platform"
    secret_name: str | None = None


def secret_name(provider: str) -> str:
    return f"{provider}.api_key"


def env_name(provider: str) -> str:
    return f"NEWSPILOT_{provider.upper().replace('-', '_').replace('.', '_')}_API_KEY"


class KeyResolver:
    def __init__(self, store: SecretStore | None = None, env: Mapping[str, str] | None = None) -> None:
        self._store = store
        self._env = os.environ if env is None else env

    def _secrets(self) -> SecretStore:
        if self._store is None:
            self._store = SecretStore(LocalKeyProvider.from_env())
        return self._store

    def resolve(self, session: Session, provider: str) -> ResolvedKey:
        ctx = current_context(session)
        name = secret_name(provider)
        row = session.get(TenantSecret, (ctx.tenant_id, name))
        if row is not None:
            if row.status == "invalid":
                raise MissingKeyError(
                    f"the site's {name} was rejected by {provider} ({row.check_message or 'no detail'}); "
                    "replace it to continue"
                )
            value = self._secrets().get(session, name)
            if value is not None:
                return ResolvedKey(value, "tenant", name)
        platform = (self._env.get(env_name(provider)) or "").strip()
        if platform:
            return ResolvedKey(SecretValue(platform), "platform")
        raise MissingKeyError(f"no {provider} key: set the site secret {name} or {env_name(provider)}")
