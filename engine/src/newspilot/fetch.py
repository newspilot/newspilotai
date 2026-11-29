# SPDX-License-Identifier: AGPL-3.0-only
"""Fetching feeds and pages from the open web: safely, politely and within limits.

- **Public addresses only.** Every host, including every redirect target, must resolve to public IP addresses.
  Private, loopback, link-local (cloud metadata) and other reserved ranges are refused. On a hosted service,
  customers type in feed addresses, and this stops one of them pointing the server at internal systems. (A host
  could still change its DNS between the check and the connection; the check closes the common cases, not that
  one.)
- **robots.txt is respected**, following RFC 9309. A 4xx answer means no rules, so the page may be fetched. A 5xx
  answer, or an unreachable robots.txt, means nothing may be fetched for now. The user agent identifies itself
  as NewsPilotAI.
- **Opt-outs are noticed.** A `tdm-reservation: 1` header (the TDM Reservation Protocol) is reported, so the caller
  can treat the outlet as link-only.
- **Limits:** http and https only, at most 5 redirects, a timeout, and a size cap (5 MB by default).
- **Conditional requests:** pass etag and last_modified and an unchanged feed costs almost nothing.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import urllib.robotparser
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import httpx

from newspilot import __version__

ROBOTS_AGENT = "NewsPilotAI"
MAX_BYTES = 5_000_000
MAX_REDIRECTS = 5
TIMEOUT_SECONDS = 20.0

Resolver = Callable[[str, int], list[str]]


def user_agent() -> str:
    contact = os.environ.get("NEWSPILOT_PUBLIC_URL") or "https://github.com/newspilot/newspilotai"
    return f"{ROBOTS_AGENT}/{__version__} (+{contact})"


class FetchError(Exception):
    """A fetch was refused or failed. reason is short and stable: blocked_address, robots, too_large, http_<code>,
    network, bad_url, too_many_redirects."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


@dataclass(frozen=True)
class FetchResult:
    url: str  # after redirects
    status: int
    content: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    not_modified: bool = False
    tdm_reserved: bool = False

    @property
    def etag(self) -> str | None:
        return self.headers.get("etag")

    @property
    def last_modified(self) -> str | None:
        return self.headers.get("last-modified")


def _system_resolver(host: str, port: int) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


class Fetcher:
    def __init__(
        self,
        *,
        http: httpx.Client | None = None,
        resolver: Resolver | None = None,
        max_bytes: int = MAX_BYTES,
        respect_robots: bool = True,
    ) -> None:
        self._http = http or httpx.Client(timeout=TIMEOUT_SECONDS)
        self._resolve = resolver or _system_resolver
        self._max_bytes = max_bytes
        self._respect_robots = respect_robots
        self._robots: dict[str, urllib.robotparser.RobotFileParser | bool] = {}

    # ── checks ──────────────────────────────────────────────────────────────────────────────────────────────────

    def _check_url(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchError("bad_url", url[:200])
        port = parts.port or (443 if parts.scheme == "https" else 80)
        try:
            ipaddress.ip_address(parts.hostname)
            addresses = [parts.hostname]  # an address written in the URL is checked as it is, not looked up
        except ValueError:
            addresses = None
        try:
            addresses = addresses or self._resolve(parts.hostname, port)
        except (OSError, UnicodeError) as e:
            raise FetchError("network", f"cannot resolve {parts.hostname}") from e
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise FetchError("blocked_address", f"{parts.hostname} is not a public address")

    def allowed_by_robots(self, url: str) -> bool:
        if not self._respect_robots:
            return True
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            self._robots[origin] = self._load_robots(origin)
        rules = self._robots[origin]
        return rules if isinstance(rules, bool) else rules.can_fetch(ROBOTS_AGENT, url)

    def _load_robots(self, origin: str) -> urllib.robotparser.RobotFileParser | bool:
        try:
            result = self._get(f"{origin}/robots.txt", {}, check_robots=False, raise_for_status=False)
        except FetchError as e:
            return e.reason == "too_large"  # an enormous robots.txt is ignored; anything unreachable means "wait"
        if 400 <= result.status < 500:
            return True  # RFC 9309: no rules
        if result.status >= 500 or result.status < 200 or result.status >= 300:
            return False  # RFC 9309: assume complete disallow while the server has trouble
        parser = urllib.robotparser.RobotFileParser()
        parser.parse(result.content.decode("utf-8", errors="replace").splitlines())
        return parser

    # ── fetching ────────────────────────────────────────────────────────────────────────────────────────────────

    def get(self, url: str, *, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        return self._get(url, headers, check_robots=True, raise_for_status=True)

    def _get(self, url: str, extra: dict[str, str], *, check_robots: bool, raise_for_status: bool) -> FetchResult:
        headers = {"User-Agent": user_agent(), "Accept": "*/*", **extra}
        for _ in range(MAX_REDIRECTS + 1):
            self._check_url(url)
            if check_robots and not self.allowed_by_robots(url):
                raise FetchError("robots", f"robots.txt disallows {url[:200]}")
            try:
                with self._http.stream("GET", url, headers=headers, follow_redirects=False) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        url = urljoin(url, resp.headers["location"])
                        continue
                    lowered = {k.lower(): v for k, v in resp.headers.items()}
                    tdm = lowered.get("tdm-reservation", "").strip() == "1"
                    if resp.status_code == 304:
                        return FetchResult(str(resp.url), 304, headers=lowered, not_modified=True, tdm_reserved=tdm)
                    if raise_for_status and not 200 <= resp.status_code < 300:
                        raise FetchError(f"http_{resp.status_code}", url[:200])
                    declared = lowered.get("content-length", "")
                    if declared.isdigit() and int(declared) > self._max_bytes:
                        raise FetchError("too_large", f"{declared} bytes")
                    body = bytearray()
                    for chunk in resp.iter_bytes():
                        body += chunk
                        if len(body) > self._max_bytes:
                            raise FetchError("too_large", f"over {self._max_bytes} bytes")
                    return FetchResult(str(resp.url), resp.status_code, bytes(body), lowered, tdm_reserved=tdm)
            except httpx.HTTPError as e:
                raise FetchError("network", type(e).__name__) from e
        raise FetchError("too_many_redirects", url[:200])
