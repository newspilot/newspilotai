# SPDX-License-Identifier: AGPL-3.0-only
"""The engine's small web process: `newspilot serve`.

It answers Slack's button clicks at /slack/<site>/interactions, a health check at /healthz, the read-only articles
API at /api/v1 (newspilot.api), the admin panel at /admin, and serves the built-in website (newspilot.website) on
every other address, for the site whose domain the request is for. It needs a public HTTPS address so Slack can
reach it (on Coolify and similar hosts, give the service a domain). It uses the
same environment variables as the worker.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs

from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from newspilot import slack
from newspilot.tenancy import tenant_id_for_slug

LOG = logging.getLogger("newspilot.web")
MAX_BODY_BYTES = 64 * 1024  # Slack's click payloads are a few kilobytes
_SITE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def create_app(
    sessions: sessionmaker[Session],
    *,
    client_factory: slack.ClientFactory | None = None,
    store: Any = None,
    cms_factory: Any = None,
    mailer: Any = None,
) -> Starlette:
    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    async def slack_interactions(request: Request) -> Response:
        site = request.path_params["site"]
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return PlainTextResponse("too large", status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return PlainTextResponse("too large", status_code=413)
        tenant_id = await run_in_threadpool(tenant_id_for_slug, sessions, site) if _SITE.match(site) else None
        if tenant_id is None:
            return PlainTextResponse("not found", status_code=404)
        secret = await run_in_threadpool(slack.signing_secret, sessions, tenant_id, store)
        ok = slack.verify_signature(
            secret,
            request.headers.get("x-slack-request-timestamp", ""),
            request.headers.get("x-slack-signature", ""),
            body,
        )
        if not ok:  # also when the site has no signing secret: no clicks are accepted then
            return PlainTextResponse("invalid signature", status_code=401)
        try:
            payload = json.loads(parse_qs(body.decode("utf-8")).get("payload", ["{}"])[0])
        except (UnicodeDecodeError, ValueError):
            return PlainTextResponse("bad request", status_code=400)
        if not isinstance(payload, dict):
            return PlainTextResponse("bad request", status_code=400)
        try:
            outcome = await run_in_threadpool(slack.handle_interaction, sessions, tenant_id, payload, store)
        except Exception:
            LOG.exception("site %s: a Slack click could not be handled", site)
            outcome = slack.Outcome(
                reply="Something went wrong, and the story idea was not changed. Please try again.",
                response_url=payload.get("response_url"),
            )
        return Response(status_code=200, background=BackgroundTask(slack.follow_up, outcome, client_factory))

    from newspilot import api
    from newspilot.admin.app import create_routes as admin_routes
    from newspilot.website.app import create_routes

    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/slack/{site}/interactions", slack_interactions, methods=["POST"]),
            # The read-only articles API, at /api/v1 on the site's own address (newspilot.api).
            *api.routes(sessions),
            # The admin panel, at /admin on the site's own address.
            *admin_routes(sessions, store=store, slack_factory=client_factory, cms_factory=cms_factory, mailer=mailer),
            # The built-in website: every other address, for the site whose domain the request is for.
            *create_routes(sessions, client_factory=cms_factory, store=store),
        ]
    )
