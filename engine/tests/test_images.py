# SPDX-License-Identifier: AGPL-3.0-only
"""Licensed images: where they may come from, what is recorded, the AI fallback and the backfill."""

from __future__ import annotations

import dataclasses
import itertools
import json
import struct
import zlib

import httpx
import pytest
from sqlalchemy import select

from newspilot import directus, directus_schema, image_search, images, leads, settings, sources, workflow
from newspilot.db import ArticleImage, ArticleImageState, ResearchSource
from newspilot.image_search import Sources, dimensions, licence_from_name, licence_from_url, page_licence_and_image
from newspilot.secret_store import SecretStore
from newspilot.tenancy import TenantContext, tenant_session
from tests.fakes import FakeWeb
from tests.test_directus import URL, FakeDirectus


def png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = lambda kind, body: struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))  # noqa: E731
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


BIG, SMALL = png(1600, 900), png(400, 300)
_COUNT = itertools.count()
REF = "https://news.example.org/council-budget"
OPEN_REF = "https://open.example.net/report"
PRESS_REF = "https://press.example.com/release"


# ── licences and files ──────────────────────────────────────────────────────────────────────────────────────


def test_only_open_licences_are_accepted():
    assert licence_from_url("https://creativecommons.org/licenses/by-sa/4.0/")[0] == "CC BY-SA 4.0"
    assert licence_from_url("https://creativecommons.org/publicdomain/zero/1.0/")[0] == "CC0 1.0"
    for bad in ("https://creativecommons.org/licenses/by-nc/4.0/", "https://creativecommons.org/licenses/by-nd/4.0/",
                "https://example.com/terms", None):  # fmt: skip
        assert licence_from_url(bad) is None
    assert licence_from_name("CC BY 4.0")[0] == "CC BY 4.0" and licence_from_name("Public domain")[0] == "Public domain"
    for bad in ("CC BY-NC-SA 4.0", "Fair use", "All rights reserved", "Copyrighted", ""):
        assert licence_from_name(bad) is None


def test_image_sizes_are_read_from_the_file_itself():
    assert dimensions(BIG) == ("image/png", 1600, 900)
    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xc0\x00\x11\x08\x02\x58\x03\x20"
    assert dimensions(jpeg + b"\x00" * 20) == ("image/jpeg", 800, 600)
    assert dimensions(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>") is None


def test_a_page_must_declare_its_licence():
    page = ('<link rel="license" href="https://creativecommons.org/licenses/by/4.0/">'
            '<meta property="og:image" content="/img/photo.jpg">')  # fmt: skip
    licence, image, _ = page_licence_and_image(page, OPEN_REF)
    assert licence[0] == "CC BY 4.0" and image == "https://open.example.net/img/photo.jpg"
    assert page_licence_and_image('<meta property="og:image" content="/x.jpg">', REF)[0] is None


def test_ai_illustrations_are_labelled_inside_the_file():
    labelled = images.label_ai(BIG, "A calm scene")
    assert b"trainedAlgorithmicMedia" in labelled and dimensions(labelled) == ("image/png", 1600, 900)
    i = 33  # the new chunk follows IHDR and has a valid checksum
    length = struct.unpack(">I", labelled[i : i + 4])[0]
    body = labelled[i + 4 : i + 8 + length]
    assert body[:4] == b"iTXt" and struct.unpack(">I", labelled[i + 8 + length : i + 12 + length])[0] == zlib.crc32(
        body
    )


# ── the pipeline ────────────────────────────────────────────────────────────────────────────────────────────


class FakeLLM:
    def __init__(self, *, check="fits", brief_ok=True, person=""):
        self.check, self.brief_ok, self.person, self.calls, self.checked = check, brief_ok, person, [], []

    def complete(self, session, stage, messages, **kw):
        self.calls.append(stage)
        if stage == "image_brief":
            if not self.brief_ok:
                raise RuntimeError("down")
            reply = {"queries": ["riverside town hall"], "subject": "Riverside town hall", "scene": "a town hall model",
                     "alt": "Riverside town hall", "person": self.person}  # fmt: skip
        elif self.check == "down":
            raise RuntimeError("vision model down")
        else:
            self.checked.append(messages[1]["content"][0]["text"])
            fits = self.check == "fits" or (self.check == "second" and self.calls.count("image_check") > 1)
            reply = {"fits": fits, "problem": "none" if fits else "wrong_subject", "reason": "checked",
                     "alt": "The mayor speaking outside the town hall."}  # fmt: skip
        return type("R", (), {"text": json.dumps(reply)})()

    def image(self, session, prompt, **kw):
        self.calls.append("image")
        self.prompt = prompt
        return BIG, "image/png"


def commons(results):
    pages = [{"title": f"File:{r['name']}.jpg", "imageinfo": [{
        "url": r["url"], "thumburl": r["url"], "mime": "image/jpeg", "descriptionurl": f"https://commons.wikimedia.org/wiki/File:{r['name']}",
        "extmetadata": {"LicenseShortName": {"value": r["licence"]}, "Artist": {"value": "<a href='x'>Jane Doe</a>"},
                        "LicenseUrl": {"value": r.get("licence_url", "")}}}]} for r in results]  # fmt: skip
    return {"query": {"pages": pages}}


def api(commons_results=(), openverse_results=()):
    def handler(request):
        if request.url.host == "commons.wikimedia.org":
            return httpx.Response(200, json=commons(commons_results))
        return httpx.Response(200, json={"results": list(openverse_results)})

    return httpx.Client(transport=httpx.MockTransport(handler))


def sources_for(web: FakeWeb, client) -> Sources:
    return Sources(web.fetcher(), web.fetcher(respect_robots=False, max_bytes=image_search.MAX_FILE_BYTES), client)


@pytest.fixture
def site(sessions, two_tenants, keys):
    ctx = dataclasses.replace(two_tenants[0], actor="system:setup")
    store = SecretStore(keys)
    with tenant_session(sessions, ctx) as s:
        settings.put(s, directus.URL_SETTING, URL)
        store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
    cms = FakeDirectus({c.name: {f.name for f in c.fields} for c in directus_schema.LAYOUT})
    return dataclasses.make_dataclass("Site", ["ctx", "store", "cms"])(ctx, store, cms)


def _article(sessions, ctx, refs=()):
    with tenant_session(sessions, dataclasses.replace(ctx, actor="user:editor")) as s:
        lead, _ = leads.get_or_create(s, source_url=f"{REF}?n={next(_COUNT)}", title="Council passes budget")
        leads.approve(s, lead.id)
        for i, (url, outlet) in enumerate(refs):
            s.add(ResearchSource(tenant_id=ctx.tenant_id, lead_id=lead.id, url=url, url_hash=f"{i:064d}",
                                 outlet=outlet, role="related", fetched_via="direct"))  # fmt: skip
    with tenant_session(sessions, TenantContext(ctx.tenant_id, actor="system:pipeline")) as s:
        art = workflow.create_article(s, title="Council passes riverside budget", standfirst="It passed.",
                                      body_html="<p>Text.</p>", lead_id=lead.id)  # fmt: skip
        workflow.submit_for_review(s, art.id)
        return art.id


def _run(sessions, site, llm, srcs):
    return images.run(sessions, site.ctx, llm=llm, sources=srcs, cms_factory=site.cms, store=site.store)


def _rows(sessions, ctx, article_id):
    with tenant_session(sessions, ctx) as s:
        rows = list(s.scalars(select(ArticleImage).where(ArticleImage.article_id == article_id)
                              .order_by(ArticleImage.created_at)))  # fmt: skip
        state = s.get(ArticleImageState, article_id)
        return rows, state


@pytest.mark.usefixtures("database")
def test_a_licensed_photo_is_chosen_with_its_provenance(sessions, site):
    article_id = _article(sessions, site.ctx)
    web = FakeWeb(
        {"https://upload.example.org/nc.jpg": (200, {}, BIG), "https://upload.example.org/ok.jpg": (200, {}, BIG)}
    )
    srcs = sources_for(web, api(commons_results=[
        {"name": "NC", "url": "https://upload.example.org/nc.jpg", "licence": "CC BY-NC-SA 4.0"},
        {"name": "Town hall", "url": "https://upload.example.org/ok.jpg", "licence": "CC BY-SA 4.0",
         "licence_url": "https://creativecommons.org/licenses/by-sa/4.0"}]))  # fmt: skip
    out = _run(sessions, site, FakeLLM(), srcs)
    rows, state = _rows(sessions, site.ctx, article_id)
    assert out.photos == 1 and state.has == "photo" and state.next_at is None
    img = rows[0]
    assert (img.origin, img.licence, img.creator, img.check_result) == (
        "wikimedia",
        "CC BY-SA 4.0",
        "Jane Doe",
        "passed",
    )
    assert img.credit == "Jane Doe / Wikimedia Commons (CC BY-SA 4.0)" and img.width == 1600
    assert web.hits("https://upload.example.org/nc.jpg") == 0  # a non-commercial licence is never even downloaded
    uploaded = site.cms.files[img.directus_file_id]
    assert uploaded["data"] == BIG and "creativecommons.org/licenses/by-sa/4.0" in uploaded["description"]


@pytest.mark.usefixtures("database")
def test_reference_images_only_with_an_open_licence_or_a_press_outlet(sessions, site):
    with tenant_session(sessions, site.ctx) as s:
        sources.set_press_images(s, "press.example.com", True)
        sources.set_rule(s, "news.example.org", "link_only")
    article_id = _article(sessions, site.ctx, refs=[(REF, "news.example.org"), (PRESS_REF, "press.example.com")])
    page = '<meta property="og:image" content="https://press.example.com/hero.jpg">'
    web = FakeWeb({PRESS_REF: (200, {}, page), "https://press.example.com/hero.jpg": (200, {}, BIG),
                   REF: (200, {}, '<meta property="og:image" content="https://news.example.org/a.jpg">')})  # fmt: skip
    _run(sessions, site, FakeLLM(), sources_for(web, api()))
    rows, _ = _rows(sessions, site.ctx, article_id)
    assert rows[0].origin == "press" and rows[0].credit == "press.example.com (press image)"
    assert web.hits(REF) == 0  # a link-only outlet is never fetched


@pytest.mark.usefixtures("database")
def test_an_unlicensed_reference_image_is_skipped(sessions, site):
    article_id = _article(sessions, site.ctx, refs=[(OPEN_REF, "open.example.net")])
    web = FakeWeb({OPEN_REF: (200, {}, '<meta property="og:image" content="https://open.example.net/p.jpg">')})
    out = _run(sessions, site, FakeLLM(), sources_for(web, api()))
    assert out.photos == 0 and out.illustrations == 1 and web.hits("https://open.example.net/p.jpg") == 0
    rows, _ = _rows(sessions, site.ctx, article_id)
    assert rows[0].origin == "ai"


@pytest.mark.usefixtures("database")
def test_the_vision_check_rejects_the_wrong_subject_and_fails_open(sessions, site):
    files = {f"https://upload.example.org/{n}.jpg": (200, {}, BIG) for n in ("a", "b")}
    results = [{"name": n, "url": f"https://upload.example.org/{n}.jpg", "licence": "CC BY 4.0"} for n in ("a", "b")]
    first = _article(sessions, site.ctx)
    _run(sessions, site, FakeLLM(check="second"), sources_for(FakeWeb(files), api(commons_results=results)))
    assert _rows(sessions, site.ctx, first)[0][0].file_url.endswith("/b.jpg")  # the first did not show the subject

    site2 = _article(sessions, site.ctx)
    _run(sessions, site, FakeLLM(check="down"), sources_for(FakeWeb(files), api(commons_results=results)))
    img = _rows(sessions, site.ctx, site2)[0][0]
    assert img.check_result == "unavailable" and "used anyway" in img.check_note


def test_a_photo_of_a_person_must_name_them():
    c = image_search.Candidate("wikimedia", "https://upload.example.org/x.jpg",
                               "https://commons.wikimedia.org/wiki/File:Albert_Einstein_sticks_his_tongue_1951.jpg",
                               "Public domain", None, title="Albert Einstein sticks his tongue 1951")  # fmt: skip
    assert not images.names_person(c, "Josh Tongue")  # a word of the name is not the person
    assert images.names_person(c, "Albert Einstein")
    by_address = image_search.Candidate("openverse", "https://upload.example.org/Vrinda_Dinesh_2024.jpg", None, "CC BY",
                                        None, title="IMG_2041")  # fmt: skip
    assert images.names_person(by_address, "Vrinda Dinesh") and not images.names_person(by_address, "Jhulan Goswami")


@pytest.mark.usefixtures("database")
def test_a_story_about_a_person_only_gets_a_photo_that_names_them(sessions, site):
    article_id = _article(sessions, site.ctx)
    files = {f"https://upload.example.org/{n}.jpg": (200, {}, BIG) for n in ("tongue", "player", "tongue-bowling")}
    results = [
        {"name": "Albert Einstein sticks his tongue 1951", "url": "https://upload.example.org/tongue.jpg"},
        {"name": "Jhulan Goswami fielding", "url": "https://upload.example.org/player.jpg"},
        {"name": "Josh Tongue bowling for Worcestershire", "url": "https://upload.example.org/tongue-bowling.jpg"},
    ]
    web = FakeWeb(files)
    llm = FakeLLM(person="Josh Tongue")
    _run(sessions, site, llm, sources_for(web, api(commons_results=[{**r, "licence": "CC BY 4.0"} for r in results])))
    img = _rows(sessions, site.ctx, article_id)[0][0]
    assert img.file_url.endswith("/tongue-bowling.jpg") and img.alt == "The mayor speaking outside the town hall."
    assert web.hits("https://upload.example.org/tongue.jpg") == web.hits("https://upload.example.org/player.jpg") == 0
    assert llm.checked == ["Story subject: Riverside town hall\nThe story is about: Josh Tongue\n"
                           "File title: Josh Tongue bowling for Worcestershire\nThis is a photo for it."]  # fmt: skip

    # no photo names them: an illustration, never someone else's photo
    other = _article(sessions, site.ctx)
    licensed = [{**r, "licence": "CC BY 4.0"} for r in results]
    _run(sessions, site, FakeLLM(person="Vrinda Dinesh"), sources_for(FakeWeb(files), api(commons_results=licensed)))
    assert _rows(sessions, site.ctx, other)[0][0].origin == "ai"


@pytest.mark.usefixtures("database")
def test_small_images_are_not_used(sessions, site):
    article_id = _article(sessions, site.ctx)
    web = FakeWeb({"https://upload.example.org/s.jpg": (200, {}, SMALL)})
    out = _run(sessions, site, FakeLLM(), sources_for(web, api(commons_results=[
        {"name": "s", "url": "https://upload.example.org/s.jpg", "licence": "CC0"}])))  # fmt: skip
    assert out.photos == 0 and _rows(sessions, site.ctx, article_id)[0][0].origin == "ai"


@pytest.mark.usefixtures("database")
def test_without_a_photo_a_labelled_illustration_then_the_backfill(sessions, site):
    article_id = _article(sessions, site.ctx)
    llm = FakeLLM()
    out = _run(sessions, site, llm, sources_for(FakeWeb(), api()))
    rows, state = _rows(sessions, site.ctx, article_id)
    ai = rows[0]
    assert out.illustrations == 1 and ai.ai_generated and ai.credit == "AI-generated illustration"
    assert b"trainedAlgorithmicMedia" in site.cms.files[ai.directus_file_id]["data"]
    assert "No people" in llm.prompt and "Not a photograph" in llm.prompt
    assert (
        state.has == "ai"
        and state.searches == 1
        and 59 <= (state.next_at - state.created_at).total_seconds() / 60 <= 61
    )

    item = site.cms.create(directus_schema.ARTICLES, {"featured_image": ai.directus_file_id})  # sent to Directus
    with tenant_session(sessions, site.ctx) as s:
        s.add(directus.ArticlePublication(article_id=article_id, tenant_id=site.ctx.tenant_id, target="directus",
                                          external_id=str(item["id"]), slug="x", sent_revision_id=article_id,
                                          remote_status="draft"))  # fmt: skip
        s.get(ArticleImageState, article_id).next_at = s.get(ArticleImageState, article_id).created_at
    web = FakeWeb({"https://upload.example.org/p.jpg": (200, {}, BIG)})
    out = _run(sessions, site, FakeLLM(), sources_for(web, api(commons_results=[
        {"name": "p", "url": "https://upload.example.org/p.jpg", "licence": "CC BY 4.0"}])))  # fmt: skip
    rows, state = _rows(sessions, site.ctx, article_id)
    assert out.replaced == 1 and state.has == "photo" and [r.status for r in rows] == ["replaced", "current"]
    assert site.cms.article(item["id"])["featured_image"] == rows[1].directus_file_id  # shown in Directus too


@pytest.mark.usefixtures("database")
def test_the_backfill_stops_after_its_schedule_and_keeps_an_editors_choice(sessions, site):
    article_id = _article(sessions, site.ctx)
    srcs = sources_for(FakeWeb(), api())
    _run(sessions, site, FakeLLM(), srcs)
    for _ in images.SCHEDULE_HOURS:
        with tenant_session(sessions, site.ctx) as s:
            s.get(ArticleImageState, article_id).next_at = s.get(ArticleImageState, article_id).created_at
        _run(sessions, site, FakeLLM(), srcs)
    _, state = _rows(sessions, site.ctx, article_id)
    assert state.searches == 1 + len(images.SCHEDULE_HOURS) and state.next_at is None

    other = _article(sessions, site.ctx)
    _run(sessions, site, FakeLLM(), srcs)
    item = site.cms.create(directus_schema.ARTICLES, {"featured_image": "editors-own-file"})
    with tenant_session(sessions, site.ctx) as s:
        s.add(directus.ArticlePublication(article_id=other, tenant_id=site.ctx.tenant_id, target="directus",
                                          external_id=str(item["id"]), slug="y", sent_revision_id=other,
                                          remote_status="draft"))  # fmt: skip
        s.get(ArticleImageState, other).next_at = s.get(ArticleImageState, other).created_at
    out = _run(sessions, site, FakeLLM(), srcs)
    assert out.kept_editor == 1 and _rows(sessions, site.ctx, other)[1].has == "editor"
    assert site.cms.article(item["id"])["featured_image"] == "editors-own-file"


@pytest.mark.usefixtures("database")
def test_articles_go_to_directus_with_their_image(sessions, site):
    from newspilot.db import Article

    article_id = _article(sessions, site.ctx)
    assert directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store).drafts == 0  # waits for images
    _run(sessions, site, FakeLLM(brief_ok=False), sources_for(FakeWeb(), api()))  # brief down: the headline is used
    directus.run(sessions, site.ctx, client_factory=site.cms, store=site.store)
    item = site.cms.article()
    rows, _ = _rows(sessions, site.ctx, article_id)
    assert item["featured_image"] == rows[0].directus_file_id and item["featured_image_credit"] == rows[0].credit
    with tenant_session(sessions, site.ctx) as s:
        assert s.get(Article, article_id).status == "in_review"
