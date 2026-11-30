# SPDX-License-Identifier: AGPL-3.0-only
"""A Directus shared by several sites (directus.site): each site sees, writes and changes only its own items, and
with approval outside Directus (directus.review = outside), Directus receives only approved articles."""

from __future__ import annotations

import dataclasses

import pytest
from sqlalchemy import select

from newspilot import directus, directus_schema, gate, quality, settings, workflow
from newspilot.db import Article, ArticlePublication, Category
from newspilot.secret_store import SecretStore
from newspilot.tenancy import tenant_session
from newspilot.website.content import DirectusContent
from tests.test_directus import URL, FakeDirectus, _article

ARTICLES, CATEGORIES, AUTHORS = directus_schema.ARTICLES, directus_schema.CATEGORIES, directus_schema.AUTHORS
CHECKED = dict.fromkeys(workflow.REQUIRED_CHECKLIST, True)


@pytest.fixture
def shared(sessions, two_tenants, keys):
    """Two sites, alpha and beta, in one Directus, both approving outside it. Both have a section called "city"."""
    store = SecretStore(keys)
    cms = FakeDirectus({c.name: {f.name for f in c.fields} for c in directus_schema.layout(shared=True)})
    cms.data[CATEGORIES] = {10: {"id": 10, "name": "City", "slug": "city", "site": "alpha"},
                            11: {"id": 11, "name": "City", "slug": "city", "site": "beta"}}  # fmt: skip
    cms.data[AUTHORS] = {20: {"id": 20, "name": "Asha Rao", "slug": "asha-rao", "site": "alpha"},
                         21: {"id": 21, "name": "Ben Ode", "slug": "ben-ode", "site": "beta"}}  # fmt: skip
    sites = {}
    for ctx, key in ((two_tenants[0], "alpha"), (two_tenants[1], "beta")):
        ctx = dataclasses.replace(ctx, actor="system:setup")
        with tenant_session(sessions, ctx) as s:
            settings.put(s, directus.URL_SETTING, URL)
            settings.put(s, directus.SITE_KEY_SETTING, key)
            settings.put(s, directus.REVIEW_SETTING, "outside")
            store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
            cfg = directus.config(s, store)
        directus.sync(sessions, ctx, directus.client_for(cfg, cms))
        sites[key] = dataclasses.make_dataclass("Site", ["ctx", "cfg"])(ctx, cfg)
    yield dataclasses.make_dataclass("Shared", ["cms", "store", "alpha", "beta"])(cms, store, sites["alpha"],
                                                                                   sites["beta"])  # fmt: skip


def _run(sessions, shared, site):
    return directus.run(sessions, site.ctx, client_factory=shared.cms, store=shared.store)


def _approve(sessions, ctx, article_id):
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:cloud:editor")) as s:
        art = s.get(Article, article_id)
        workflow.approve(s, article_id, art.current_revision_id, CHECKED)


@pytest.mark.usefixtures("database")
def test_each_site_sees_and_writes_only_its_own_items(sessions, shared):
    for site, author in ((shared.alpha, "Asha Rao"), (shared.beta, "Ben Ode")):
        with tenant_session(sessions, site.ctx) as s:
            cat = s.scalars(select(Category)).one()
            assert cat.external_id == ("10" if site is shared.alpha else "11")
            assert directus.byline(s, None).name == author

    article_id = _article(sessions, shared.alpha.ctx)
    _approve(sessions, shared.alpha.ctx, article_id)
    out = _run(sessions, shared, shared.alpha)
    assert out.published == 1
    (item,) = [i for i in shared.cms.data[ARTICLES].values()]
    assert item["site"] == "alpha" and item["status"] == "published" and item["category"] == 10

    beta = directus.client_for(shared.beta.cfg, shared.cms)
    assert beta.items(ARTICLES) == [] and [c["id"] for c in beta.items(CATEGORIES)] == [11]
    with pytest.raises(directus.DirectusError, match="not this site's"):
        beta.update(ARTICLES, str(item["id"]), {"title": "Taken over"})
    with pytest.raises(directus.DirectusError, match="not this site's"):
        beta.save_version(ARTICLES, str(item["id"]), None, {"title": "Taken over"})
    alpha = directus.client_for(shared.alpha.cfg, shared.cms)
    alpha.update(ARTICLES, str(item["id"]), {"site": "beta", "title": "Moved?"})
    assert shared.cms.data[ARTICLES][item["id"]]["site"] == "alpha"  # an item never moves to another site
    created = beta.create(CATEGORIES, {"name": "Sport", "slug": "sport", "site": "alpha"})
    assert created["site"] == "beta"  # and is always created for the site that made it

    assert _run(sessions, shared, shared.beta).published == 0  # beta's pass leaves alpha's article alone
    assert DirectusContent(beta).latest(limit=10) == []  # nor does beta's website show it
    assert [s.title for s in DirectusContent(alpha).latest(limit=10)] == ["Moved?"]


@pytest.mark.usefixtures("database")
def test_addresses_need_to_be_unique_only_within_a_site(sessions, shared):
    ids = []
    for site in (shared.alpha, shared.beta):
        article_id = _article(sessions, site.ctx)
        _approve(sessions, site.ctx, article_id)
        _run(sessions, shared, site)
        ids.append(article_id)
    slugs = [i["slug"] for i in shared.cms.data[ARTICLES].values()]
    assert slugs == ["council-passes-budget", "council-passes-budget"]
    layout = directus_schema.layout(shared=True)
    assert not any(f.schema.get("is_unique") for c in layout for f in c.fields)
    assert all(c.fields[-1].name == "site" for c in layout)


@pytest.mark.usefixtures("database")
def test_with_approval_outside_directus_only_approved_articles_go_there(sessions, shared):
    article_id = _article(sessions, shared.alpha.ctx)  # in review: waits for a person
    assert _run(sessions, shared, shared.alpha).drafts == 0 and ARTICLES not in shared.cms.data
    with tenant_session(sessions, shared.alpha.ctx) as s:
        assert s.get(ArticlePublication, article_id) is None
    _approve(sessions, shared.alpha.ctx, article_id)
    assert _run(sessions, shared, shared.alpha).published == 1
    with tenant_session(sessions, shared.alpha.ctx) as s:
        art = s.get(Article, article_id)
        assert art.status == "published" and art.disclosure == "human_reviewed"

    # An update to the live article (a follow-up or refresh): nothing goes out until it is approved, and then the
    # live item changes; no Directus content version is made.
    with tenant_session(sessions, dataclasses.replace(shared.alpha.ctx, actor="system:pipeline")) as s:
        rev = workflow.add_revision(s, article_id, title="Council passes budget", standfirst="It passed.",
                                    body_html="<p>Update: signed.</p><p>The council passed the budget.</p>",
                                    origin="update")  # fmt: skip
        findings = quality.Findings(words=8)
        checks = dict.fromkeys(("quality_gate", "information_gain", "sources_credited"), True)
        gate._record(s, shared.alpha.ctx, article_id, (rev.id, rev.content_hash), outcome="passed",
                     findings=findings, checks=checks, score=80)  # fmt: skip
    _run(sessions, shared, shared.alpha)
    (item,) = shared.cms.data[ARTICLES].values()
    assert "Update:" not in item["content"] and not getattr(shared.cms, "versions", {})
    _approve(sessions, shared.alpha.ctx, article_id)
    _run(sessions, shared, shared.alpha)
    assert "Update:" in item["content"]


@pytest.mark.usefixtures("database")
def test_files_go_in_the_sites_own_folder(sessions, shared):
    alpha = directus.client_for(shared.alpha.cfg, shared.cms)
    beta = directus.client_for(shared.beta.cfg, shared.cms)
    a1 = alpha.upload(b"x", "a.png", "image/png", title="a", description="")
    a2 = alpha.upload(b"y", "b.png", "image/png", title="b", description="")
    b1 = beta.upload(b"z", "c.png", "image/png", title="c", description="")
    folders = {f: shared.cms.files[f]["folder"] for f in (a1, a2, b1)}
    assert folders[a1] == folders[a2] != folders[b1]
    assert sorted(shared.cms.folders.values()) == ["site-alpha", "site-beta"]


@pytest.mark.usefixtures("database")
def test_without_a_site_key_nothing_changes(sessions, two_tenants, keys):
    store = SecretStore(keys)
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    with tenant_session(sessions, ctx) as s:
        settings.put(s, directus.URL_SETTING, URL)
        store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
        cfg = directus.config(s, store)
    cms = FakeDirectus()
    assert (cfg.site_key, cfg.review) == (None, "directus") and directus.client_for(cfg, cms) is cms
    assert directus_schema.layout() is directus_schema.LAYOUT
    assert "site" not in {f.name for c in directus_schema.LAYOUT for f in c.fields}
