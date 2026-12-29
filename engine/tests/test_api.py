# SPDX-License-Identifier: AGPL-3.0-only
"""The read-only articles API: keys, what it returns, the changes feed, and the admin page that makes keys."""

from __future__ import annotations

import dataclasses
import re

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from newspilot import api, categories, workflow
from newspilot.db import ApiKey, Article, AuditEntry, Tenant
from newspilot.tenancy import tenant_session
from newspilot.web import create_app
from tests.test_admin import HOST, panel  # noqa: F401 (fixture)
from tests.test_linking import _draft, _published, site  # noqa: F401 (fixture)

SITE_HOST = "links.example.org"  # the domain test_linking's site fixture gives tenant A


def _key(sessions, ctx, name="n8n"):
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:ada")) as s:
        return api.create_key(s, name)[1]


def _client(sessions):
    return TestClient(create_app(sessions), base_url=f"https://{SITE_HOST}")


def _get(client, path, key=None, host=SITE_HOST, **params):
    headers = {"host": host, **({"authorization": f"Bearer {key}"} if key else {})}
    return client.get(path, headers=headers, params=params)


@pytest.mark.usefixtures("database")
def test_keys_are_shown_once_kept_as_hashes_and_can_be_revoked(sessions, site):  # noqa: F811
    key = _key(sessions, site.ctx)
    assert key.startswith("npk_") and len(key) > 40
    with tenant_session(sessions, site.ctx) as s:
        row = s.scalars(select(ApiKey)).one()
        assert row.hash != key and key not in (row.prefix, row.hash) and key.startswith(row.prefix)
        assert row.created_by == "user:ada"
        actions = s.scalars(select(AuditEntry.action).where(AuditEntry.target_id == str(row.id))).all()
    assert actions == ["api_key.created"]
    client = _client(sessions)
    assert _get(client, "/api/v1/site", key).status_code == 200
    with tenant_session(sessions, dataclasses.replace(site.ctx, actor="user:ada")) as s:
        api.revoke_key(s, row.id)
    r = _get(client, "/api/v1/site", key)
    assert r.status_code == 401 and "revoked" in r.json()["error"]


@pytest.mark.usefixtures("database")
def test_requests_need_a_valid_key_for_this_site(sessions, site, two_tenants):  # noqa: F811
    client = _client(sessions)
    for header in (None, "Basic abc", "Bearer nope", "Bearer npk_wrong"):
        r = client.get("/api/v1/articles", headers={"host": SITE_HOST, **({"authorization": header} if header else {})})
        assert r.status_code == 401, header
        assert "cache-control" in r.headers and "access-control-allow-origin" not in r.headers
    other = two_tenants[1]
    with tenant_session(sessions, other) as s:
        s.get(Tenant, other.tenant_id).domain = "other.example.org"
    try:
        key = _key(sessions, site.ctx)
        assert _get(client, "/api/v1/site", key).status_code == 200
        assert _get(client, "/api/v1/site", key, host="other.example.org").status_code == 401  # another site's key
        assert _get(client, "/api/v1/site", key, host="nobody.example.org").status_code == 404
    finally:
        with tenant_session(sessions, other) as s:
            s.get(Tenant, other.tenant_id).domain = None


@pytest.mark.usefixtures("database")
def test_it_returns_published_articles_only_as_approved(sessions, site):  # noqa: F811
    art, _ = _published(sessions, site, "Riverside housing budget passes", "<p>The budget passed.</p>")
    _draft(sessions, site, "<p>Not approved yet.</p>")
    client, key = _client(sessions), _key(sessions, site.ctx)

    info = _get(client, "/api/v1/site", key).json()
    assert info["url"] == f"https://{SITE_HOST}" and {"slug": "city", "name": "City"} in info["sections"]
    assert info["language"] and info["timezone"]

    listed = _get(client, "/api/v1/articles", key).json()
    assert [a["id"] for a in listed["articles"]] == [str(art)] and listed["more"] is False
    one = _get(client, f"/api/v1/articles/{art}", key).json()
    assert one == listed["articles"][0]
    assert one["title"] == "Riverside housing budget passes" and one["body_html"] == "<p>The budget passed.</p>"
    assert one["url"] == f"https://{SITE_HOST}/city/riverside-housing-budget-passes"
    assert one["section"] == {"slug": "city", "name": "City"}
    assert one["reviewed_by_editor"] is True and "approved by an editor" in one["disclosure"]
    assert one["published_at"].endswith("Z")
    assert _get(client, "/api/v1/articles/not-an-id", key).status_code == 404
    assert _get(client, "/api/v1/articles/00000000-0000-0000-0000-000000000000", key).status_code == 404


@pytest.mark.usefixtures("database")
def test_the_changes_feed_reports_published_updated_and_taken_down(sessions, site):  # noqa: F811
    art, _ = _published(sessions, site, "Library opens on Sundays", "<p>From May.</p>")
    client, key = _client(sessions), _key(sessions, site.ctx)

    first = _get(client, "/api/v1/changes", key).json()
    assert [(c["type"], c["id"]) for c in first["changes"]] == [("article.published", str(art))]
    assert first["changes"][0]["article"]["title"] == "Library opens on Sundays"
    cursor = first["next"]
    assert _get(client, "/api/v1/changes", key, after=cursor).json()["changes"] == []  # nothing new

    editor = dataclasses.replace(site.ctx, actor="user:editor")
    with tenant_session(sessions, editor) as s:
        s.get(Article, art).category_id = categories.upsert(s, slug="culture", name="Culture").id
    updated = _get(client, "/api/v1/changes", key, after=cursor).json()
    assert [c["type"] for c in updated["changes"]] == ["article.updated"]
    assert updated["changes"][0]["article"]["section"]["slug"] == "culture"

    with tenant_session(sessions, editor) as s:
        workflow.unpublish(s, art, "a complaint")
    gone = _get(client, "/api/v1/changes", key, after=updated["next"]).json()
    assert [(c["type"], c["article"]) for c in gone["changes"]] == [("article.unpublished", None)]
    assert _get(client, "/api/v1/articles", key).json()["articles"] == []
    assert _get(client, "/api/v1/changes", key, after="soon").status_code == 400


@pytest.mark.usefixtures("database")
def test_each_key_has_an_hourly_limit(sessions, site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "LIMITER", api._Hourly(2))
    client, key = _client(sessions), _key(sessions, site.ctx)
    assert [_get(client, "/api/v1/site", key).status_code for _ in range(3)] == [200, 200, 429]


@pytest.mark.usefixtures("database")
def test_a_site_has_a_limited_number_of_keys(sessions, site):  # noqa: F811
    for i in range(api.MAX_KEYS):
        _key(sessions, site.ctx, f"tool {i}")
    with pytest.raises(api.ApiError, match="up to"):
        _key(sessions, site.ctx)
    with pytest.raises(api.ApiError, match="name"):
        _key(sessions, site.ctx, "  ")


@pytest.mark.usefixtures("database")
def test_admins_make_and_revoke_keys_in_the_panel(panel):  # noqa: F811
    panel.login()
    page = panel.client.get("/admin/api", headers={"host": HOST})
    assert page.status_code == 200 and f"https://{HOST}/api/v1/articles" in page.text and "No keys yet" in page.text
    made = panel.post("/admin/api", {"action": "create", "name": "n8n"})
    key = re.search(r'value="(npk_[^"]+)"', made.text).group(1)
    listed = panel.client.get("/admin/api", headers={"host": HOST}).text
    assert key not in listed and key[:12] in listed  # shown once, then only its first characters
    key_id = re.search(r'name="key" value="([^"]+)"', listed).group(1)
    assert panel.post("/admin/api", {"action": "revoke", "key": key_id}).status_code == 303
    assert "No keys yet" in panel.client.get("/admin/api", headers={"host": HOST}).text

    panel.login("ed@example.org", "editor password 1")  # editors can't
    assert panel.client.get("/admin/api", headers={"host": HOST}).status_code == 403
