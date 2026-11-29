# SPDX-License-Identifier: AGPL-3.0-only
"""Test doubles shared by several test files."""

from __future__ import annotations

import httpx

from newspilot.fetch import Fetcher

PUBLIC = "93.184.216.34"


class FakeWeb:
    """Serves scripted responses per URL and counts requests. Unknown URLs get 404."""

    def __init__(self, pages=None, addresses=None):
        self.pages = dict(pages or {})
        self.addresses = addresses or {}
        self.requests: list[httpx.Request] = []

    def resolve(self, host, port):
        return self.addresses.get(host, [PUBLIC])

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, headers, body = self.pages.get(str(request.url), (404, {}, b"not found"))
        return httpx.Response(status, headers=headers, content=body if isinstance(body, bytes) else body.encode())

    def fetcher(self, **kw):
        return Fetcher(http=httpx.Client(transport=httpx.MockTransport(self.handler)), resolver=self.resolve, **kw)

    def hits(self, url):
        return sum(1 for r in self.requests if str(r.url) == url)
