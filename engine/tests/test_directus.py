# SPDX-License-Identifier: AGPL-3.0-only
"""Publishing to Directus: the layout, syncing categories and authors, drafts for editors, and what editors do."""

from __future__ import annotations

import dataclasses
import itertools

import pytest
from sqlalchemy import select

from newspilot import directus, directus_schema, leads, publish_mode, settings, workflow
from newspilot.db import Approval, Article, ArticleImageState, ArticleRevision, Author, Category
from newspilot.secret_store import SecretStore, SecretValue
from newspilot.tenancy import TenantContext, tenant_session

URL = "https://cms.example.org"
BOT = "bot-user"
EDITOR = "editor-1"
ALL_TICKED = list(directus_schema.REVIEW_CHECKLIST)
ALL_PASS = dict.fromkeys(workflow.AUTO_CHECKS, True)


class FakeDirectus:
    """An in-memory Directus. Used as the client factory: calling it returns itself."""

    def __init__(self, layout: dict[str, set[str]] | None = None) -> None:
        self.data: dict[str, dict[int, dict]] = {}
        self.layout = layout if layout is not None else {}
        self.requests: list[tuple[str, str]] = []
        self.files: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._clock = itertools.count(1)

    def __call__(self, url, token):
        return self

    def me(self):
        return BOT

    def request(self, method, path, *, params=None, json=None):
        self.requests.append((method, path))
        if path == "/folders":
            self.folders = getattr(self, "folders", {})
            if method == "POST":
                self.folders[f"folder-{len(self.folders) + 1}"] = json["name"]
                return {"id": f"folder-{len(self.folders)}"}
            wanted = (params or {}).get("filter[name][_eq]")
            return [{"id": k} for k, name in self.folders.items() if name == wanted]
        if path == "/collections/Articles":
            self.collection_meta = getattr(self, "collection_meta", {})
            if method == "PATCH":
                self.collection_meta.update(json["meta"])
            return {"meta": dict(self.collection_meta)}
        if path == "/collections":
            self.layout[json["collection"]] = {f["field"] for f in json["fields"]}
            if json["collection"] == "Articles":
                self.collection_meta = {"versioning": json["meta"].get("versioning", False)}
        elif path.startswith("/fields/"):
            self.layout[path.split("/")[2]].add(json["field"])

    def existing_layout(self):
        return {k: set(v) for k, v in self.layout.items()}

    def items(self, collection, fields=None, limit=-1, **filters):
        rows = list(self.data.get(collection, {}).values())
        if "filter[slug][_eq]" in filters:
            rows = [r for r in rows if r.get("slug") == filters["filter[slug][_eq]"]]
        if "filter[id][_eq]" in filters:
            rows = [r for r in rows if str(r["id"]) == str(filters["filter[id][_eq]"])]
        if "filter[id][_in]" in filters:
            wanted = set(filters["filter[id][_in]"].split(","))
            rows = [r for r in rows if str(r["id"]) in wanted]
        for key, value in filters.items():  # any other equality filter, such as filter[site][_eq]
            if key.endswith("][_eq]") and key not in ("filter[slug][_eq]", "filter[id][_eq]"):
                name = key[len("filter[") : -len("][_eq]")]
                rows = [r for r in rows if str(r.get(name)) == str(value)]
        return [dict(r) for r in rows]

    def _stamp(self, row, user):
        row.update(date_updated=f"t{next(self._clock)}", user_updated=user)
        return dict(row)

    def create(self, collection, data):
        row = {"id": next(self._ids), **data}
        self.data.setdefault(collection, {})[row["id"]] = row
        return self._stamp(row, BOT)

    def upload(self, data, filename, media_type, *, title, description, folder=None):
        file_id = f"file-{len(self.files) + 1}"
        self.files[file_id] = {"data": data, "type": media_type, "title": title, "description": description,
                               "folder": folder}  # fmt: skip
        return file_id

    def save_version(self, collection, item_id, version_id, data):
        self.versions = getattr(self, "versions", {})
        version_id = version_id or f"version-{len(self.versions) + 1}"
        self.versions.setdefault(version_id, {"item": item_id, "data": {}})["data"].update(data)
        return version_id

    def promote(self, version_id, user=EDITOR):
        """An editor promotes a content version: its changes go live on the item."""
        v = self.versions.pop(version_id)
        return self.update(directus_schema.ARTICLES, v["item"], v["data"], user=user)

    def update(self, collection, item_id, data, *, user=BOT):
        row = self.data[collection][int(item_id)]
        row.update(data)
        return self._stamp(row, user)

    def editor(self, item_id, user=EDITOR, **changes):
        """A person changes an article in the Directus app."""
        return self.update(directus_schema.ARTICLES, item_id, changes, user=user)

    def article(self, item_id=None):
        rows = self.data.get(directus_schema.ARTICLES, {})
        return dict(rows[item_id] if item_id else next(iter(rows.values())))


# ── the layout ──────────────────────────────────────────────────────────────────────────────────────────────


def test_the_layout_only_adds_what_is_missing():
    empty = directus_schema.plan({})
    assert [s.name for s in empty if s.kind == "collection"] == ["Categories", "author", "Articles", "legal_page"]
    assert {s.name for s in empty if s.kind == "relation"} >= {"category", "author", "featured_image", "redirect_to"}

    complete = {c.name: {f.name for f in c.fields} for c in directus_schema.LAYOUT}
    assert directus_schema.plan(complete) == []

    older = {**complete, "Articles": complete["Articles"] - {"sources", "ai_disclosure", "newspilot_id"} | {"extra"}}
    steps = directus_schema.plan(older)
    assert {str(s) for s in steps} == {f"add field Articles.{n}" for n in ("sources", "ai_disclosure", "newspilot_id")}


def test_the_checklist_in_directus_is_the_engines_checklist():
    assert directus_schema.REVIEW_CHECKLIST == workflow.REQUIRED_CHECKLIST


def test_directus_must_be_a_public_https_address():
    public = lambda h, p: ["93.184.216.34"]  # noqa: E731
    directus.check_address(URL, allow_private=False, resolver=public)
    for bad in ("http://cms.example.org", "https://10.0.0.5", "https://169.254.169.254", "ftp://cms.example.org"):
        with pytest.raises(directus.DirectusError):
            directus.check_address(bad, allow_private=False, resolver=public)
    with pytest.raises(directus.DirectusError):
        directus.check_address(URL, allow_private=False, resolver=lambda h, p: ["192.168.1.9"])
    directus.check_address("http://directus:8055", allow_private=True)  # a self-hosted private network, if allowed


# ── a site publishing to Directus ───────────────────────────────────────────────────────────────────────────


@pytest.fixture
def site(sessions, two_tenants, keys):
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    store = SecretStore(keys)
    with tenant_session(sessions, ctx) as s:
        settings.put(s, directus.URL_SETTING, URL)
        store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
    cms = FakeDirectus({c.name: {f.name for f in c.fields} for c in directus_schema.LAYOUT})
    cms.data[directus_schema.CATEGORIES] = {
        10: {"id": 10, "name": "City", "slug": "city", "description": "Local government"},
        11: {"id": 11, "name": "Sport", "slug": "sport"},
    }
    cms.data[directus_schema.AUTHORS] = {20: {"id": 20, "name": "Asha Rao", "slug": "asha-rao"}}
    directus.sync(sessions, ctx, cms)
    return dataclasses.make_dataclass("Site", ["ctx", "store", "cms"])(ctx, store, cms)


def _run(sessions, site, **kw):
    return directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store, **kw)


def _article(sessions, ctx, *, mode="human", category="city"):
    """An article that passed its checks: in review (human mode) or auto-approved (auto mode)."""
    person = dataclasses.replace(ctx, actor="user:editor")
    with tenant_session(sessions, person) as s:
        cat = s.scalars(select(Category).where(Category.slug == category)).one()
        lead, _ = leads.get_or_create(s, source_url=f"https://n.example/{category}-{mode}", title="Budget passes")
        leads.approve(s, lead.id, cat.id)
        if mode == "auto":
            publish_mode.set_site_mode(s, "auto")
    with tenant_session(sessions, TenantContext(ctx.tenant_id, actor="system:pipeline")) as s:
        art = workflow.create_article(s, title="Council passes budget", standfirst="It passed.",
                                      body_html="<p>The council passed the budget.</p>", lead_id=lead.id)  # fmt: skip
        workflow.submit_for_review(s, art.id)
        if mode == "auto":
            workflow.auto_approve(s, art.id, ALL_PASS)
        # The image step ran (and found nothing): the article may go to Directus (see test_images for images).
        s.add(ArticleImageState(article_id=art.id, tenant_id=ctx.tenant_id, has="none"))
        return art.id


def _state(sessions, ctx, article_id):
    with tenant_session(sessions, ctx) as s:
        art = s.get(Article, article_id)
        approvals = list(s.scalars(select(Approval).where(Approval.article_id == article_id)))
        rev = s.get(ArticleRevision, art.current_revision_id)
        return art, approvals, rev


@pytest.mark.usefixtures("database")
def test_categories_and_authors_come_from_directus(sessions, site):
    with tenant_session(sessions, site.ctx) as s:
        cats = {c.slug: c for c in s.scalars(select(Category))}
        authors = list(s.scalars(select(Author)))
    assert cats["city"].external_id == "10" and cats["city"].description == "Local government"
    assert [(a.name, a.is_default) for a in authors] == [("Asha Rao", True)]  # the only author is the default

    del site.cms.data[directus_schema.CATEGORIES][11]
    directus.sync(sessions, site.ctx, site.cms)
    with tenant_session(sessions, site.ctx) as s:
        assert s.scalars(select(Category).where(Category.slug == "sport")).one().active is False


@pytest.mark.usefixtures("database")
def test_setup_adds_the_layout_and_a_demo_author_once(sessions, two_tenants, keys):
    ctx = dataclasses.replace(two_tenants[1], actor="cli:owner")
    with tenant_session(sessions, ctx) as s:
        settings.put(s, directus.URL_SETTING, URL)
    cms = FakeDirectus({})
    preview = directus.setup(sessions, ctx, SecretValue("admin"), apply=False, client_factory=cms)
    assert "add collection Articles" in preview and not cms.layout and not cms.data  # a dry run changes nothing
    directus.setup(sessions, ctx, SecretValue("admin"), apply=True, client_factory=cms)
    assert set(cms.layout) == {"Articles", "Categories", "author", "legal_page"}
    assert [a["name"] for a in cms.data["author"].values()] == ["Demo Author"]
    with tenant_session(sessions, ctx) as s:
        demo = s.scalars(select(Author)).one()
    assert demo.is_demo and demo.is_default
    assert directus.setup(sessions, ctx, SecretValue("admin"), apply=True, client_factory=cms) == []

    cms.collection_meta = {"versioning": False}  # an older layout: versioning gets turned on, nothing else changes
    steps = directus.setup(sessions, ctx, SecretValue("admin"), apply=True, client_factory=cms)
    assert steps == ["turn on content versioning for Articles (updates to live articles are reviewed as versions)"]
    assert cms.collection_meta["versioning"] is True

    cms.data["author"][demo_id := int(demo.external_id)]["name"] = "Priya Shah"  # the owner renames it
    directus.sync(sessions, ctx, cms)
    with tenant_session(sessions, ctx) as s:
        assert s.scalars(select(Author).where(Author.external_id == str(demo_id))).one().is_demo is False


@pytest.mark.usefixtures("database")
def test_a_draft_goes_to_directus_and_the_editor_publishing_it_is_the_approval(sessions, site):
    article_id = _article(sessions, site.ctx)
    first = _run(sessions, site)
    item = site.cms.article()
    assert first.drafts == 1 and item["status"] == "draft" and item["newspilot_id"] == str(article_id)
    assert (item["category"], item["author"], item["slug"]) == (10, 20, "council-passes-budget")
    assert item["sources"] == [] and item["content"] == "<p>The council passed the budget.</p>"
    assert _state(sessions, site.ctx, article_id)[0].status == "in_review"
    assert _run(sessions, site).drafts == 0  # sent once

    site.cms.editor(item["id"], status="published", review_checklist=ALL_TICKED)
    second = _run(sessions, site)
    art, approvals, _ = _state(sessions, site.ctx, article_id)
    assert second.approved_in_cms == 1 and art.status == "published" and art.disclosure == "human_reviewed"
    assert [(a.decision, a.approver) for a in approvals] == [("approved", f"user:directus:{EDITOR}")]
    assert site.cms.article()["ai_disclosure"] == "human_reviewed"
    assert site.cms.article()["published_at"]  # filled in: editors rarely set it, and the website needs it
    assert _run(sessions, site).approved_in_cms == 0  # our own update is not a new decision


@pytest.mark.usefixtures("database")
def test_publishing_without_the_checklist_is_put_back(sessions, site):
    article_id = _article(sessions, site.ctx)
    _run(sessions, site)
    item = site.cms.article()
    site.cms.editor(item["id"], status="published", review_checklist=["facts_checked"])
    out = _run(sessions, site)
    assert out.put_back == 1 and site.cms.article()["status"] == "draft"
    assert "quotes checked" in out.notices[-1] and _state(sessions, site.ctx, article_id)[0].status == "in_review"


@pytest.mark.usefixtures("database")
def test_publishing_with_newspilots_own_account_is_not_a_persons_approval(sessions, site):
    article_id = _article(sessions, site.ctx)
    _run(sessions, site)
    site.cms.editor(site.cms.article()["id"], user=BOT, status="published", review_checklist=ALL_TICKED)
    out = _run(sessions, site)
    assert out.put_back == 1 and site.cms.article()["status"] == "draft"
    assert _state(sessions, site.ctx, article_id)[0].status == "in_review"


@pytest.mark.usefixtures("database")
def test_an_editors_changes_are_saved_as_their_revision(sessions, site):
    article_id = _article(sessions, site.ctx)
    _run(sessions, site)
    site.cms.editor(site.cms.article()["id"], status="published", review_checklist=ALL_TICKED,
                    content="<p>The council passed the budget on Tuesday.</p>")  # fmt: skip
    _run(sessions, site)
    art, approvals, rev = _state(sessions, site.ctx, article_id)
    assert rev.origin == "human_edit" and "Tuesday" in rev.body_html and rev.created_by == f"user:directus:{EDITOR}"
    assert art.published_revision_id == rev.id and approvals[-1].revision_id == rev.id

    site.cms.editor(site.cms.article()["id"], content="<p>Corrected: Wednesday.</p>")  # a fix to the live article
    assert _run(sessions, site).edited_in_cms == 1
    art, _, rev = _state(sessions, site.ctx, article_id)
    assert art.status == "published" and "Wednesday" in rev.body_html and art.published_revision_id == rev.id


@pytest.mark.usefixtures("database")
def test_unpublishing_and_deleting_in_directus_are_recorded(sessions, site):
    article_id = _article(sessions, site.ctx)
    _run(sessions, site)
    item_id = site.cms.article()["id"]
    site.cms.editor(item_id, status="published", review_checklist=ALL_TICKED)
    _run(sessions, site)
    site.cms.editor(item_id, status="draft")
    assert _run(sessions, site).taken_down == 1 and _state(sessions, site.ctx, article_id)[0].status == "unpublished"
    site.cms.editor(item_id, status="published")
    _run(sessions, site)
    assert _state(sessions, site.ctx, article_id)[0].status == "published"  # put live again by a person

    other = _article(sessions, site.ctx, category="sport")
    _run(sessions, site)
    del site.cms.data["Articles"][max(site.cms.data["Articles"])]
    _run(sessions, site)
    assert _state(sessions, site.ctx, other)[0].status == "rejected"


@pytest.mark.usefixtures("database")
def test_auto_mode_publishes_within_the_sites_limits(sessions, site):
    with tenant_session(sessions, site.ctx) as s:
        settings.put(s, "publish.daily_limit", 1)
    first = _article(sessions, site.ctx, mode="auto")
    out = _run(sessions, site)
    item = site.cms.article()
    assert out.published == 1 and item["status"] == "published" and item["ai_disclosure"] == "not_human_reviewed"
    assert _state(sessions, site.ctx, first)[0].status == "published"

    second = _article(sessions, site.ctx, mode="auto", category="sport")
    out = _run(sessions, site)
    assert out.waiting == 1 and len(site.cms.data["Articles"]) == 1  # over the limit: nothing went out
    assert _state(sessions, site.ctx, second)[0].status == "approved"


@pytest.mark.usefixtures("database")
def test_the_demo_author_is_published_with_a_warning(sessions, site):
    with tenant_session(sessions, site.ctx) as s:
        s.scalars(select(Author)).one().is_demo = True
    _article(sessions, site.ctx)
    out = _run(sessions, site)
    assert out.drafts == 1 and "demo author" in out.notices[-1]


@pytest.mark.usefixtures("database")
def test_categories_can_share_an_author(sessions, site):
    site.cms.data["author"][21] = {"id": 21, "name": "Ravi Iyer", "slug": "ravi-iyer"}
    directus.sync(sessions, site.ctx, site.cms)
    with tenant_session(sessions, dataclasses.replace(site.ctx, actor="cli:owner")) as s:
        for cat in ("city", "sport"):
            directus.set_category_author(s, cat, "ravi-iyer")
    _article(sessions, site.ctx)
    _run(sessions, site)
    assert site.cms.article()["author"] == 21


@pytest.mark.usefixtures("database")
def test_a_site_without_directus_is_left_alone(sessions, two_tenants):
    assert directus.run(sessions, two_tenants[1], client_factory=FakeDirectus()).configured is False


@pytest.mark.usefixtures("database")
def test_the_worker_publishes_and_syncs(sessions, site):
    from newspilot import worker

    _article(sessions, site.ctx)
    run = worker.SiteRun(site.ctx.tenant_id)
    deps = worker.Deps(cms=site.cms, secrets=site.store)
    worker._publish(sessions, site.ctx, deps, run)
    assert run.done == {"cms_drafts": 1} and not run.errors
    worker._cms_sync(sessions, site.ctx, deps, run)  # synced minutes ago (the fixture): not due yet
    assert "cms_synced" not in run.done
