# SPDX-License-Identifier: AGPL-3.0-only
"""Which model each pipeline step uses.

The engine asks the active ModelRouter for a ModelChoice at every model call. The default router reads the
models.<stage> operator settings and falls back to the stage defaults (see llm.stages), so self-hosters choose their
own models.

Another installation can supply its own router, for example one that chooses models centrally and runs A/B tests.
Set NEWSPILOT_MODEL_ROUTER to "package.module:attribute", where the attribute is a router instance, or a class or
factory that takes no arguments. The engine then never reads the model settings, and nothing in the core depends on
that router's code.
"""

from __future__ import annotations

import importlib
import os
import uuid
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from sqlalchemy.orm import Session

from newspilot import settings
from newspilot.llm.stages import MODEL_ID, STAGES


class UnknownStageError(KeyError):
    """A model was requested for a step that does not exist."""


@dataclass(frozen=True)
class ModelRoute:
    model: str
    temperature: float | None = None
    max_tokens: int | None = None
    provider: str = "openrouter"

    def __post_init__(self) -> None:
        if not MODEL_ID.match(self.model):
            raise ValueError(f"invalid model id {self.model!r}")


@dataclass(frozen=True)
class ModelChoice:
    stage: str
    route: ModelRoute
    # An experiment label (for example "draft-2026-12-b"), recorded with the usage so variants can be compared.
    variant: str | None = None
    # Where the choice came from: "default", "settings" or the name of a custom router.
    source: str = "default"


@runtime_checkable
class ModelRouter(Protocol):
    def choose(
        self, session: Session, stage: str, *, article_id: uuid.UUID | None = None, lead_id: uuid.UUID | None = None
    ) -> ModelChoice: ...


def _stage(stage: str):
    try:
        return STAGES[stage]
    except KeyError as e:
        raise UnknownStageError(f"no pipeline step called {stage!r}; known: {', '.join(STAGES)}") from e


class SettingsModelRouter:
    """The default: the tenant's models.<stage> setting, merged over the stage default."""

    name = "settings"

    def choose(
        self, session: Session, stage: str, *, article_id: uuid.UUID | None = None, lead_id: uuid.UUID | None = None
    ) -> ModelChoice:
        info = _stage(stage)
        stored = settings.get(session, f"models.{stage}", None)
        merged = {**info.default, **(stored or {})}
        return ModelChoice(stage=stage, route=ModelRoute(**merged), source="settings" if stored else "default")


def family(model: str) -> str:
    """The vendor part of a model id: "anthropic/claude-haiku-5.5" -> "anthropic"."""
    return model.split("/", 1)[0]


def route_warnings(session: Session, router: ModelRouter | None = None) -> list[str]:
    """Advice about the current choices, for the settings page. Never blocks anything."""
    router = router or get_router()
    draft = router.choose(session, "draft").route.model
    review = router.choose(session, "review").route.model
    out = []
    if family(draft) == family(review):
        out.append(
            f"The review step uses the same model family as drafting ({family(draft)}). A model grading its own "
            "family's work is a weaker check; consider a different family for models.review."
        )
    return out


_router: ModelRouter | None = None


def _load(spec: str) -> ModelRouter:
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise ValueError("NEWSPILOT_MODEL_ROUTER must look like package.module:attribute")
    obj = getattr(importlib.import_module(module_name), attr)
    # A class (or a factory function) is called to make the router; an instance is used as it is. Note that a class
    # with a choose() method also "looks like" a ModelRouter, so check for classes first.
    is_factory = isinstance(obj, type) or (callable(obj) and not hasattr(obj, "choose"))
    router = obj() if is_factory else obj
    if not isinstance(router, ModelRouter):
        raise TypeError(f"{spec} is not a ModelRouter (it needs a choose() method)")
    return router


def get_router() -> ModelRouter:
    global _router
    if _router is None:
        spec = os.environ.get("NEWSPILOT_MODEL_ROUTER", "").strip()
        _router = _load(spec) if spec else SettingsModelRouter()
    return _router


def set_router(router: ModelRouter | None) -> None:
    """Install a router in code (or None to go back to the environment / default)."""
    global _router
    _router = router
