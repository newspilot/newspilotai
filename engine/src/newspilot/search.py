# SPDX-License-Identifier: AGPL-3.0-only
"""News search providers for research.

A SearchProvider finds recent coverage of a story and can read a page's text through the provider's own crawler.
The Exa adapter is the first one; others can implement the same two methods.

Keys follow the same rule as AI models (llm.keys): the site's own key (secret "exa.api_key") first, else the
installation's (NEWSPILOT_EXA_API_KEY). Every call is recorded in usage_records (kind "search"), including failures.
"""

from __future__ import annotations

import datetime as dt
import os
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import httpx
from sqlalchemy.orm import Session

from newspilot.fetch import host_of
from newspilot.llm import usage
from newspilot.llm.keys import KeyResolver

TIMEOUT_SECONDS = 60.0


class SearchError(RuntimeError):
    """A search provider call failed."""


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    text: str
    published_at: dt.datetime | None

    @property
    def outlet(self) -> str:
        return host_of(self.url)


class SearchProvider(Protocol):
    name: str

    def news(
        self, session: Session, query: str, *, days: int, limit: int, lead_id: uuid.UUID | None = None
    ) -> list[SearchResult]: ...

    def contents(self, session: Session, url: str, *, lead_id: uuid.UUID | None = None) -> str | None: ...


def _date(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def _cost(data: dict[str, Any]) -> Decimal | None:
    total = (data.get("costDollars") or {}).get("total") if isinstance(data.get("costDollars"), dict) else None
    try:
        return Decimal(str(total)) if total is not None else None
    except (InvalidOperation, ValueError):
        return None


class ExaSearch:
    name = "exa"

    def __init__(
        self, *, http: httpx.Client | None = None, keys: KeyResolver | None = None, base_url: str | None = None
    ) -> None:
        self._http = http or httpx.Client(timeout=TIMEOUT_SECONDS)
        self._keys = keys or KeyResolver()
        self._base = base_url or os.environ.get("NEWSPILOT_EXA_BASE_URL") or "https://api.exa.ai"

    def _post(self, session: Session, path: str, body: dict[str, Any], lead_id: uuid.UUID | None) -> dict[str, Any]:
        key = self._keys.resolve(session, "exa")
        base = {
            "kind": "search",
            "stage": "research",
            "provider": "exa",
            "model": path.strip("/"),
            "key_source": key.source,
            "lead_id": lead_id,
            "units": 1,
        }
        started = time.monotonic()
        try:
            resp = self._http.post(
                f"{self._base}{path}",
                json=body,
                headers={"x-api-key": key.value.reveal(), "Content-Type": "application/json"},
            )
        except httpx.HTTPError as e:
            usage.record(
                session,
                **base,
                ok=False,
                error=f"network error: {type(e).__name__}",
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            raise SearchError(f"exa {path}: network error") from e
        latency = int((time.monotonic() - started) * 1000)
        if resp.status_code >= 400:
            usage.record(session, **base, ok=False, error=f"HTTP {resp.status_code}", latency_ms=latency)
            raise SearchError(f"exa {path}: HTTP {resp.status_code}")
        data = resp.json() or {}
        usage.record(
            session, **base, ok=True, cost_usd=_cost(data), latency_ms=latency, request_id=data.get("requestId")
        )
        return data

    def news(
        self, session: Session, query: str, *, days: int, limit: int, lead_id: uuid.UUID | None = None
    ) -> list[SearchResult]:
        since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).strftime("%Y-%m-%dT00:00:00.000Z")
        data = self._post(
            session,
            "/search",
            {
                "query": query,
                "type": "auto",
                "category": "news",
                "numResults": limit,
                "startPublishedDate": since,
                "contents": {"text": {"maxCharacters": 4000}},
            },
            lead_id,
        )
        return [
            SearchResult(r["url"], r.get("title") or "", r.get("text") or "", _date(r.get("publishedDate")))
            for r in data.get("results") or []
            if isinstance(r, dict) and str(r.get("url", "")).startswith("http")
        ]

    def contents(self, session: Session, url: str, *, lead_id: uuid.UUID | None = None) -> str | None:
        # maxAgeHours: Exa crawls the page again if its copy is older than an hour (a story published minutes ago is
        # often not cached yet); livecrawlTimeout stops a slow site from stalling research.
        data = self._post(
            session,
            "/contents",
            {
                "urls": [url],
                "text": {"maxCharacters": 20000},
                "maxAgeHours": 1,
                "livecrawlTimeout": 12000,
            },
            lead_id,
        )
        results = data.get("results") or []
        text = (results[0].get("text") or "").strip() if results and isinstance(results[0], dict) else ""
        return text or None
