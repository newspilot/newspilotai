# SPDX-License-Identifier: AGPL-3.0-only
"""Extension points that a hosted service plugs into, without the core knowing about it.

DraftHooks run around each drafting job (one credit's worth of work: the draft, any automatic retry and the line
edit):

    before_draft(session, lead_id, *, regenerate) -> reservation    raise DraftRefused to pause drafting
    after_draft(session, lead_id, reservation, *, ok, key_source)  charge or release the reservation

key_source tells the hook whose AI key did the work ("tenant" for the site's own key, "platform" for the
installation's), so it can, for example, count a bring-your-own-key draft as half a credit.

A self-hosted install registers nothing, so there are no limits. Set NEWSPILOT_DRAFT_HOOKS to
"package.module:attribute" (an instance, or a class or factory that takes no arguments) to install hooks.
"""

from __future__ import annotations

import importlib
import os
import uuid
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.orm import Session


class DraftRefused(RuntimeError):
    """Drafting is paused for this site (for example, no credits left). The lead waits; nothing is drafted."""


@runtime_checkable
class DraftHooks(Protocol):
    def before_draft(self, session: Session, lead_id: uuid.UUID, *, regenerate: bool) -> Any: ...

    def after_draft(
        self, session: Session, lead_id: uuid.UUID, reservation: Any, *, ok: bool, key_source: str | None
    ) -> None: ...


class NoHooks:
    def before_draft(self, session, lead_id, *, regenerate):
        return None

    def after_draft(self, session, lead_id, reservation, *, ok, key_source):
        return None


_hooks: DraftHooks | None = None


def _load(spec: str) -> DraftHooks:
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise ValueError("NEWSPILOT_DRAFT_HOOKS must look like package.module:attribute")
    obj = getattr(importlib.import_module(module_name), attr)
    is_factory = isinstance(obj, type) or (callable(obj) and not hasattr(obj, "before_draft"))
    hooks = obj() if is_factory else obj
    if not isinstance(hooks, DraftHooks):
        raise TypeError(f"{spec} does not provide before_draft() and after_draft()")
    return hooks


def get_draft_hooks() -> DraftHooks:
    global _hooks
    if _hooks is None:
        spec = os.environ.get("NEWSPILOT_DRAFT_HOOKS", "").strip()
        _hooks = _load(spec) if spec else NoHooks()
    return _hooks


def set_draft_hooks(hooks: DraftHooks | None) -> None:
    global _hooks
    _hooks = hooks
