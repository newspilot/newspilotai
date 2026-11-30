# SPDX-License-Identifier: AGPL-3.0-only
"""The site's time zone (setting site.timezone): for dates shown to readers and editors, and for anything that runs
by the site's clock (such as the newsletter). Times are always stored in UTC; only showing and scheduling use the
local zone. The tzdata package supplies the zone database where the system has none (for example slim images)."""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from sqlalchemy.orm import Session

from newspilot import settings


@lru_cache(maxsize=64)
def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def site_zone(session: Session) -> ZoneInfo:
    return zone(settings.get(session, "site.timezone"))


def local(value: dt.datetime | None, tz: ZoneInfo) -> dt.datetime | None:
    return value.astimezone(tz) if value else None


@lru_cache(maxsize=1)
def names() -> list[str]:
    """Every time zone name, for the admin panel's suggestions."""
    return sorted(n for n in available_timezones() if "/" in n and not n.startswith(("Etc/", "SystemV/"))) + ["UTC"]
