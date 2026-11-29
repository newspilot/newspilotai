# SPDX-License-Identifier: AGPL-3.0-only
"""Calls to AI models through OpenRouter, with routing, retries and a usage record for every call.

    client = LLMClient()
    reply = client.complete(session, "draft", messages, article_id=article.id)

- The model comes from the active ModelRouter (llm.routing): the site's settings by default, or a custom router.
- The key comes from KeyResolver (llm.keys): the site's own key, else the installation's.
- Network errors, rate limits (429) and server errors (5xx) are retried, up to three attempts with backoff. Other
  4xx errors are not retried. A site key rejected with 401 or 403 is marked invalid.
- An empty reply is retried once. If the model stopped on its token limit (common with reasoning models), the
  retry gets a larger budget. A second empty reply raises EmptyReplyError.
- Every attempt that reached the provider is recorded in usage_records: tokens, cost (when the provider reports
  it), latency, model, variant and whose key paid. Records are written in their own transaction.

Do not call this while holding row locks: a model call can take a minute or more.
"""

from __future__ import annotations

import base64
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy.orm import Session

from newspilot.llm import usage
from newspilot.llm.keys import KeyResolver, MissingKeyError, ResolvedKey
from newspilot.llm.routing import ModelChoice, ModelRouter, get_router
from newspilot.llm.usage import independent_session
from newspilot.secret_store import SecretStore

__all__ = ["Completion", "EmptyReplyError", "LLMClient", "LLMError", "MissingKeyError", "ProviderError"]

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
TIMEOUT_SECONDS = 120.0


class LLMError(RuntimeError):
    """A model call did not produce a usable reply."""


class ProviderError(LLMError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class EmptyReplyError(LLMError):
    """The model returned no text, twice."""


@dataclass(frozen=True)
class Completion:
    text: str
    choice: ModelChoice
    model: str  # as reported by the provider
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    cost_usd: Decimal | None
    key_source: str
    request_id: str | None


def _text(data: dict[str, Any]) -> tuple[str, str | None]:
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    if isinstance(content, list):  # some providers return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content), choice.get("finish_reason")


def _image(data: dict[str, Any]) -> tuple[bytes, str] | None:
    """The first image in a reply: OpenRouter returns it as a data: URL in message.images."""
    message = ((data.get("choices") or [{}])[0].get("message")) or {}
    for item in message.get("images") or []:
        url = ((item or {}).get("image_url") or {}).get("url") or ""
        match = re.match(r"^data:(image/(?:png|jpeg|webp));base64,(.+)$", url, re.S)
        if match:
            try:
                return base64.b64decode(match.group(2), validate=False), match.group(1)
            except ValueError:
                return None
    return None


def _cost(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _error_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error") or {}
        message = err.get("message") if isinstance(err, dict) else str(err)
    except ValueError:
        message = resp.text
    return f"HTTP {resp.status_code}: {(message or '').strip()[:300]}"


class LLMClient:
    def __init__(
        self,
        *,
        http: httpx.Client | None = None,
        keys: KeyResolver | None = None,
        router: ModelRouter | None = None,
        base_url: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http or httpx.Client(timeout=TIMEOUT_SECONDS)
        self._keys = keys or KeyResolver()
        self._router = router
        self._base = base_url or os.environ.get("NEWSPILOT_OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
        self._sleep = sleep

    def complete(
        self,
        session: Session,
        stage: str,
        messages: list[dict[str, Any]],
        *,
        article_id: uuid.UUID | None = None,
        lead_id: uuid.UUID | None = None,
    ) -> Completion:
        if stage == "image":
            raise LLMError("image generation is not a chat completion; use the image client")
        choice = (self._router or get_router()).choose(session, stage, article_id=article_id, lead_id=lead_id)
        if choice.route.provider != "openrouter":
            raise LLMError(f"provider {choice.route.provider!r} is not supported yet")
        key = self._keys.resolve(session, choice.route.provider)
        ids = {"article_id": article_id, "lead_id": lead_id}

        max_tokens = choice.route.max_tokens
        for empty_retry in (False, True):
            reply = self._call(session, choice, key, messages, max_tokens, ids)
            if reply.text.strip():
                return reply
            if empty_retry:
                raise EmptyReplyError(f"{choice.route.model} returned an empty reply twice for step {stage!r}")
            if reply.finish_reason == "length":
                max_tokens = min(max((max_tokens or 2000) * 2, 8000), 32000)
        raise AssertionError("unreachable")

    def _call(
        self,
        session: Session,
        choice: ModelChoice,
        key: ResolvedKey,
        messages: list[dict[str, Any]],
        max_tokens: int | None,
        ids: dict[str, uuid.UUID | None],
    ) -> Completion:
        route = choice.route
        payload: dict[str, Any] = {
            "model": route.model,
            "messages": messages,
            # Reasoning models count hidden reasoning against max_tokens: keep it short and out of the reply.
            "reasoning": {"effort": "low", "exclude": True},
            # Ask OpenRouter to report token counts and cost.
            "usage": {"include": True},
        }
        if route.temperature is not None:
            payload["temperature"] = route.temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        headers = {"Authorization": f"Bearer {key.value.reveal()}", "X-Title": "NewsPilot AI"}
        if os.environ.get("NEWSPILOT_PUBLIC_URL"):
            headers["HTTP-Referer"] = os.environ["NEWSPILOT_PUBLIC_URL"]
        base = {
            "kind": "llm",
            "stage": choice.stage,
            "provider": route.provider,
            "model": route.model,
            "variant": choice.variant,
            "key_source": key.source,
            **ids,
        }

        last_error = "no attempt made"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            started = time.monotonic()
            try:
                resp = self._http.post(f"{self._base}/chat/completions", json=payload, headers=headers)
            except httpx.TransportError as e:
                last_error = f"network error: {type(e).__name__}"
                usage.record(session, **base, ok=False, error=last_error, latency_ms=_ms(started))
                if attempt < MAX_ATTEMPTS:
                    self._sleep(2 ** (attempt - 1))
                    continue
                raise ProviderError(last_error) from e

            latency = _ms(started)
            if resp.status_code != 200:
                last_error = _error_message(resp)
                usage.record(session, **base, ok=False, error=last_error, latency_ms=latency)
                if resp.status_code in (401, 403) and key.source == "tenant":
                    self._mark_key_invalid(session, key, last_error)
                if resp.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                    self._sleep(2 ** (attempt - 1))
                    continue
                raise ProviderError(last_error, resp.status_code)

            data = resp.json()
            text, finish = _text(data)
            u = data.get("usage") or {}
            reply = Completion(
                text=text,
                choice=choice,
                model=data.get("model") or route.model,
                finish_reason=finish,
                prompt_tokens=u.get("prompt_tokens"),
                completion_tokens=u.get("completion_tokens"),
                cost_usd=_cost(u.get("cost")),
                key_source=key.source,
                request_id=data.get("id"),
            )
            usage.record(
                session,
                **{**base, "model": reply.model},
                ok=bool(text.strip()),
                error=None if text.strip() else f"empty reply (finish_reason={finish})",
                prompt_tokens=reply.prompt_tokens,
                completion_tokens=reply.completion_tokens,
                cost_usd=reply.cost_usd,
                latency_ms=latency,
                request_id=reply.request_id,
            )
            return reply
        raise ProviderError(last_error)

    def image(self, session: Session, prompt: str, *, article_id: uuid.UUID | None = None) -> tuple[bytes, str]:
        """Generate an image for the "image" step. Returns its bytes and media type. Usage is recorded as "image"."""
        choice = (self._router or get_router()).choose(session, "image", article_id=article_id)
        if choice.route.provider != "openrouter":
            raise LLMError(f"provider {choice.route.provider!r} is not supported yet")
        key = self._keys.resolve(session, choice.route.provider)
        payload = {
            "model": choice.route.model,
            "messages": [{"role": "user", "content": prompt}],
            "modalities": ["image"],
            "usage": {"include": True},
        }
        headers = {"Authorization": f"Bearer {key.value.reveal()}", "X-Title": "NewsPilot AI"}
        base = {"kind": "image", "stage": "image", "provider": "openrouter", "model": choice.route.model,
                "variant": choice.variant, "key_source": key.source, "article_id": article_id}  # fmt: skip
        last_error = "no attempt made"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            started = time.monotonic()
            try:
                resp = self._http.post(f"{self._base}/chat/completions", json=payload, headers=headers)
            except httpx.TransportError as e:
                last_error = f"network error: {type(e).__name__}"
                usage.record(session, **base, ok=False, error=last_error, latency_ms=_ms(started))
                if attempt < MAX_ATTEMPTS:
                    self._sleep(2 ** (attempt - 1))
                    continue
                raise ProviderError(last_error) from e
            if resp.status_code != 200:
                last_error = _error_message(resp)
                usage.record(session, **base, ok=False, error=last_error, latency_ms=_ms(started))
                if resp.status_code in (401, 403) and key.source == "tenant":
                    self._mark_key_invalid(session, key, last_error)
                if resp.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                    self._sleep(2 ** (attempt - 1))
                    continue
                raise ProviderError(last_error, resp.status_code)
            data = resp.json()
            found = _image(data)
            u = data.get("usage") or {}
            usage.record(session, **{**base, "model": data.get("model") or choice.route.model}, ok=found is not None,
                         error=None if found else "no image in the reply", cost_usd=_cost(u.get("cost")),
                         latency_ms=_ms(started), request_id=data.get("id"))  # fmt: skip
            if found is None:
                raise EmptyReplyError(f"{choice.route.model} returned no image")
            return found
        raise ProviderError(last_error)

    @staticmethod
    def _mark_key_invalid(session: Session, key: ResolvedKey, message: str) -> None:
        with independent_session(session) as s:
            SecretStore(None).mark_checked(s, key.secret_name, ok=False, message=message)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
