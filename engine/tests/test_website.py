# SPDX-License-Identifier: AGPL-3.0-only
"""The built-in website: what readers see, what search engines see, and what stays private."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
import xml.etree.ElementTree as ET

import httpx
import pytest
import sqlalchemy.exc
from starlette.testclient import TestClient

from newspilot import directus, settings
from newspilot.db import Tenant
from newspilot.secret_store import SecretStore, SecretValue
from newspilot.tenancy import tenant_session
from newspilot.web import create_app
from newspilot.website import sanitize
from newspilot.website.app import AUTO_LABEL, text_on

IMG = "0f8fad5b-d9cb-469f-a165-70867728950e"
DRAFT_IMG = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
INLINE_IMG = "16fd2706-8baf-433b-82eb-8c7fada847da"
NOW = dt.datetime.now(dt.UTC)


def ago(**kw) -> str:
    return (NOW - dt.timedelta(**kw)).isoformat()


CITY = {"name": "City", "slug": "city"}
ASHA = {"name": "Asha Rao", "slug": "asha-rao", "role": "City editor", "description": "Covers the council.",
        "image": None, "expertise": ["Local government"]}  # fmt: skip


def story(n, **kw):
    base = {
        "id": n, "status": "published", "title": f"Story {n}", "slug": f"story-{n}", "short_description": f"About {n}.",
        "content": f"<p>Body of story {n}.</p>", "category": CITY, "author": ASHA, "tags": ["Budget"],
        "published_at": ago(hours=n), "featured_image": None, "ai_disclosure": "human_reviewed", "noindex": False,
        "redirect_to": None,
    }  # fmt: skip
    return {**base, **kw}


class FakeCMS:
    """Directus as the website sees it: items, filtered the way the content layer asks."""

    def __init__(self, articles, *, assets=None):
        self.articles, self.assets, self.calls = articles, assets or {}, 0

    def __call__(self, url, token):
        return self

    def items(self, collection, fields=None, sort=None, limit=-1, offset=0, search=None, **f):
        self.calls += 1
        if collection == "Categories":
            return [CITY, {"name": "Sport", "slug": "sport"}, {"name": "Search", "slug": "search"}]
        if collection == "author":
            return [ASHA]
        if collection == "legal_page":
            return [{"title": "About us", "slug": "about", "content": "<p>Who we are.</p>"}]
        rows = list(self.articles)
        if f.get("filter[status][_eq]"):
            rows = [r for r in rows if r["status"] == "published"]
        if f.get("filter[_or][1][published_at][_lte]") == "$NOW" and f.get("filter[_or][0][published_at][_null]"):
            rows = [r for r in rows if not r["published_at"] or r["published_at"] <= NOW.isoformat()]
        if "filter[redirect_to][_null]" in f:
            rows = [r for r in rows if not r.get("redirect_to")]
        if "filter[category][slug][_eq]" in f:
            rows = [r for r in rows if (r.get("category") or {}).get("slug") == f["filter[category][slug][_eq]"]]
        if "filter[author][slug][_eq]" in f:
            rows = [r for r in rows if (r.get("author") or {}).get("slug") == f["filter[author][slug][_eq]"]]
        if "filter[slug][_eq]" in f:
            rows = [r for r in rows if r["slug"] == f["filter[slug][_eq]"]]
        if "filter[content][_contains]" in f:
            rows = [r for r in rows if f["filter[content][_contains]"] in (r.get("content") or "")]
        if search:
            rows = [r for r in rows if search.lower() in (r["title"] + r["content"]).lower()]
        rows.sort(key=lambda r: r["published_at"] or "", reverse=True)
        return rows[offset:] if limit == -1 else rows[offset : offset + limit]

    def asset(self, file_id, width=None):
        return self.assets.get(file_id)


ARTICLES = [
    story(1, featured_image=IMG, content=f'<p>Body.</p><img src="https://cms.example.org/assets/{INLINE_IMG}">'),
    story(2, ai_disclosure="not_human_reviewed"),
    story(3, status="draft", featured_image=DRAFT_IMG, title="Secret draft"),
    story(4, published_at=(NOW + dt.timedelta(days=1)).isoformat(), title="Scheduled story"),
    story(5, noindex=True, title="Hidden from search"),
    story(6, redirect_to={"slug": "story-1", "category": CITY}, title="Merged story"),
    story(7, published_at=ago(days=5), title="Older story", category={"name": "Sport", "slug": "sport"}),
    story(8, title="Breakout </script><script>alert(1)</script>"),
    story(9, published_at=None, title="Published straight in Directus"),
]


@pytest.fixture
def web(sessions, two_tenants, keys):
    store = SecretStore(keys)
    sites = {}
    for ctx, domain, cms in (
        (two_tenants[0], "news.example.org", FakeCMS(ARTICLES, assets={IMG: (b"\x89PNG", "image/png"),
                                                                      INLINE_IMG: (b"GIF8", "image/gif"),
                                                                      DRAFT_IMG: (b"\x89PNG", "image/png")})),
        (two_tenants[1], "other.example.org", FakeCMS([story(1, title="Only on the other site")])),
    ):  # fmt: skip
        ctx = dataclasses.replace(ctx, actor="cli:owner")
        with tenant_session(sessions, ctx) as s:
            s.get(Tenant, ctx.tenant_id).domain = domain
            settings.put(s, directus.URL_SETTING, "https://cms.example.org")
            settings.put(s, "site.audience", "Local news for the river towns.")
            store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
        sites[domain] = cms

    current = {}
    client = TestClient(create_app(sessions, store=store, cms_factory=lambda url, token: sites[current["host"]]))

    def get(path, host="news.example.org", **kw):
        current["host"] = host
        return client.get(path, headers={"host": host}, follow_redirects=False, **kw)

    get.sites = sites
    yield get
    for ctx in two_tenants:  # free the domains for the next test (the test database is shared)
        with tenant_session(sessions, ctx) as s:
            s.get(Tenant, ctx.tenant_id).domain = None


def _jsonld(html: str) -> dict:
    return json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1))


# ── safety ──────────────────────────────────────────────────────────────────────────────────────────────────


def test_article_html_is_made_safe():
    raw = (
        '<p onclick="steal()">Hi <a href="javascript:alert(1)">x</a> <a href="https://ok.example">ok</a></p>'
        "<script>alert(1)</script><style>p{}</style><form><input name=a></form>"
        f'<img src="https://cms.example.org/assets/{IMG}?width=10" onerror="x()" alt="A">'
        '<iframe src="https://evil.example/embed"></iframe><iframe src="https://www.youtube-nocookie.com/embed/x">'
        '</iframe><img src="data:image/png;base64,AAA"><a href="//evil.example">p</a>'
    )
    out = sanitize.clean(raw, cms_url="https://cms.example.org")
    for bad in ("onclick", "javascript:", "<script", "alert(1)", "<style", "<form", "<input", "onerror",
                "evil.example", "data:image"):  # fmt: skip
        assert bad not in out
    assert f'<img src="/media/{IMG}?w=1280" alt="A" loading="lazy">' in out
    assert '<a href="https://ok.example" rel="noopener">ok</a>' in out and "youtube-nocookie.com/embed/x" in out


@pytest.mark.usefixtures("database")
def test_only_published_articles_reach_readers(web):
    home = web("/").text
    assert "Story 1" in home and "Secret draft" not in home and "Scheduled story" not in home
    assert "Published straight in Directus" in home  # no publication time: still shown
    assert web("/city/story-3").status_code == 404 and web("/city/story-4").status_code == 404


@pytest.mark.usefixtures("database")
def test_pages_send_security_headers_and_cannot_be_broken_out_of(web):
    r = web("/city/story-8")
    assert "script-src 'none'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"]
    assert "<script>alert(1)" not in r.text and _jsonld(r.text)["@graph"][1]["headline"].startswith("Breakout")


@pytest.mark.usefixtures("database")
def test_images_are_served_only_for_published_content(web):
    assert web(f"/media/{IMG}?w=700").content == b"\x89PNG"  # a published article's image
    assert web(f"/media/{INLINE_IMG}").content == b"GIF8"  # shown inside a published article
    assert web(f"/media/{DRAFT_IMG}").status_code == 404  # only a draft uses it
    assert web("/media/not-a-file").status_code == 404


def test_the_directus_client_serves_images_only_and_falls_back_from_resizing():
    def handler(request):
        if request.url.params.get("width"):
            return httpx.Response(403)
        kind = "image/svg+xml" if "svg" in request.url.path else "image/jpeg"
        return httpx.Response(200, content=b"data", headers={"content-type": kind})

    client = directus.DirectusClient("https://93.184.216.34", SecretValue("x"),
                                     http=httpx.Client(transport=httpx.MockTransport(handler)))  # fmt: skip
    assert client.asset(IMG, 640) == (b"data", "image/jpeg")
    assert client.asset("svg-file", 640) is None  # an SVG can carry scripts: never served from the site's address


# ── sites and addresses ─────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_each_domain_shows_only_its_own_site(web):
    other = web("/", host="other.example.org").text
    assert "Only on the other site" in other and "Story 2" not in other
    assert web("/", host="unknown.example.org").status_code == 404


@pytest.mark.usefixtures("database")
def test_a_domain_belongs_to_one_site_and_must_be_a_host_name(sessions, two_tenants):
    for ctx, value in ((two_tenants[0], "same.example.org"), (two_tenants[1], "same.example.org")):
        try:
            with tenant_session(sessions, ctx) as s:
                s.get(Tenant, ctx.tenant_id).domain = value
        except sqlalchemy.exc.IntegrityError:
            assert ctx is two_tenants[1]
    with tenant_session(sessions, two_tenants[0]) as s:
        s.get(Tenant, two_tenants[0].tenant_id).domain = None
    for bad in ("https://x.example", "Bad Host", "localhost"):
        with pytest.raises(sqlalchemy.exc.IntegrityError), tenant_session(sessions, two_tenants[1]) as s:
            s.get(Tenant, two_tenants[1].tenant_id).domain = bad
            s.flush()


@pytest.mark.usefixtures("database")
def test_moved_and_merged_articles_redirect(web):
    assert web("/sport/story-1").headers["location"] == "/city/story-1"  # wrong section
    assert web("/city/story-6").headers["location"] == "/city/story-1"  # merged into another
    assert web("/city").headers["location"] == "/city/"
    assert web("/no-such-section/").status_code == 404
    assert web("/search/").status_code == 404  # a category named like a reserved address is not shown as a section


# ── what readers see ────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_an_article_ends_with_the_author_and_only_auto_published_ones_are_labelled(web):
    reviewed = web("/city/story-1").text
    assert "About the author" in reviewed and "Covers the council." in reviewed and AUTO_LABEL not in reviewed
    assert reviewed.index("Body.") < reviewed.index("About the author")
    assert f'src="/media/{INLINE_IMG}?w=1280"' in reviewed and "cms.example.org" not in reviewed
    assert AUTO_LABEL in web("/city/story-2").text


@pytest.mark.usefixtures("database")
def test_sections_authors_tags_and_search(web):
    sport = web("/sport/").text
    assert "Older story" in sport and "Story 1" not in sport
    author = web("/author/asha-rao")
    assert author.status_code == 200 and _jsonld(author.text)["@graph"][1]["@type"] == "ProfilePage"
    assert "Story 2" in web("/tag/budget").text and web("/tag/nothing").status_code == 404
    found = web("/search", params={"q": "story 7"}).text
    assert "Older story" in found and 'content="noindex, follow"' in found
    assert web("/legal/about").status_code == 200 and "Who we are." in web("/legal/about").text


@pytest.mark.usefixtures("database")
def test_the_theme_uses_the_accent_with_readable_text(web, sessions, two_tenants):
    assert text_on("#ffeb3b") == "#000000" and text_on("#1a56db") == "#ffffff"
    assert "--accent:#1a56db" in web("/").text


# ── what search engines see ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_structured_data_describes_the_article(web):
    page = web("/city/story-1").text
    node = next(n for n in _jsonld(page)["@graph"] if n["@type"] == "NewsArticle")
    assert node["headline"] == "Story 1" and node["author"][0]["name"] == "Asha Rao"
    assert node["image"][0] == f"https://news.example.org/media/{IMG}?w=1920" and node["articleSection"] == "City"
    assert '<link rel="canonical" href="https://news.example.org/city/story-1">' in page
    assert 'content="noindex, follow"' in web("/city/story-5").text  # noindex is respected


@pytest.mark.usefixtures("database")
def test_sitemaps_feed_robots_and_llms_txt(web):
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locs = [e.text for e in ET.fromstring(web("/sitemap.xml").content).findall("s:url/s:loc", ns)]
    assert "https://news.example.org/city/story-1" in locs and "https://news.example.org/legal/about" in locs
    assert not any(x in " ".join(locs) for x in ("story-3", "story-4", "story-5", "story-6"))

    news = web("/news-sitemap.xml").text
    assert "story-1" in news and "story-7" not in news  # older than two days

    feed = ET.fromstring(web("/feed.xml").content)
    assert feed.find("channel/item/link").text == "https://news.example.org/city/story-1"

    robots = web("/robots.txt").text
    assert "Sitemap: https://news.example.org/sitemap.xml" in robots and "Disallow: /search" in robots
    llms = web("/llms.txt").text
    assert llms.startswith("# ") and "Local news for the river towns." in llms and "/city/story-1" in llms


@pytest.mark.usefixtures("database")
def test_directus_is_not_asked_on_every_page_view(web):
    web("/")
    before = web.sites["news.example.org"].calls
    for _ in range(5):
        web("/")
    assert web.sites["news.example.org"].calls == before


@pytest.mark.usefixtures("database")
def test_dates_are_shown_in_the_sites_time_zone(web, sessions, two_tenants):
    late = (NOW.replace(hour=20, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)).isoformat()  # 20:00 UTC
    utc_day = dt.datetime.fromisoformat(late).strftime("%-d %B %Y")
    local_day = (dt.datetime.fromisoformat(late) + dt.timedelta(hours=5, minutes=30)).strftime("%-d %B %Y")
    with tenant_session(sessions, dataclasses.replace(two_tenants[0], actor="cli:owner")) as s:
        settings.put(s, "site.timezone", "Asia/Kolkata")  # 20:00 UTC is 01:30 the next day there
    web.sites["news.example.org"].articles.append(story(10, published_at=late, title="Late story"))
    try:
        page = web("/city/story-10").text
    finally:
        web.sites["news.example.org"].articles.pop()
    assert local_day in page and utc_day not in page


def test_a_time_zone_must_be_real():
    from newspilot.settings_registry import InvalidSettingError, definition

    d = definition("site.timezone")
    assert d.coerce("Asia/Kolkata") == "Asia/Kolkata" and d.coerce("UTC") == "UTC"
    for bad in ("Mars/Olympus", "IST", "../../etc/passwd"):
        with pytest.raises(InvalidSettingError):
            d.coerce(bad)
