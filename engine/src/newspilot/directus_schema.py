# SPDX-License-Identifier: AGPL-3.0-only
"""The Directus layout NewsPilot AI publishes into: one global layout for any news site.

    newspilot directus setup my-site            # shows what would be added
    newspilot directus setup my-site --apply    # adds it (needs a Directus admin token, used once)

Four collections: Articles, Categories, author and legal_page. Their fields are the full set the earlier sites used
(so an existing site with that layout fits as it is), plus a few the engine needs: sources (the links an article
was written from), ai_disclosure (what readers are told), review_checklist (what the editor confirmed when
publishing) and newspilot_id (which engine article an item belongs to).

Setup only ever adds what is missing. It never changes or deletes a collection or field that is already there, and
running it again does nothing once everything exists. Subject-specific fields (for example a product review score)
belong in a plugin, not here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ARTICLES, CATEGORIES, AUTHORS, PAGES = "Articles", "Categories", "author", "legal_page"
REVIEW_CHECKLIST = ("facts_checked", "quotes_checked", "images_licensed", "sources_credited")
DEMO_AUTHOR = {
    "name": "Demo Author",
    "slug": "demo-author",
    "role": "Editor",
    "description": "A placeholder. Rename this author to a real person, with a real bio, before you publish.",
}


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    meta: dict[str, Any]
    schema: dict[str, Any] = field(default_factory=dict)
    related: str | None = None  # for a many-to-one field: the collection it points to

    def payload(self) -> dict[str, Any]:
        return {"field": self.name, "type": self.type, "meta": self.meta, "schema": self.schema or {}}

    def relation(self, collection: str) -> dict[str, Any] | None:
        if not self.related:
            return None
        return {
            "collection": collection,
            "field": self.name,
            "related_collection": self.related,
            "schema": {"on_delete": "SET NULL"},
            "meta": {"one_deselect_action": "nullify"},
        }


def _meta(note: str, interface: str, width: str = "full", **extra: Any) -> dict[str, Any]:
    return {"interface": interface, "note": note, "width": width, **extra}


def string(name, note, *, width="full", required=False, unique=False, choices=None, default=None) -> Field:
    meta = _meta(note, "select-dropdown" if choices else "input", width, required=required)
    if choices:
        meta["options"] = {"choices": [{"text": c.replace("_", " ").capitalize(), "value": c} for c in choices]}
        meta["display"] = "labels"
    schema: dict[str, Any] = {"max_length": 255, "is_nullable": not required, "is_unique": unique}
    if default is not None:
        schema["default_value"] = default
    return Field(name, "string", meta, schema)


def text(name, note, *, html=False) -> Field:
    return Field(
        name, "text", _meta(note, "input-rich-text-html" if html else "input-multiline"), {"is_nullable": True}
    )


def boolean(name, note) -> Field:
    return Field(name, "boolean", _meta(note, "boolean", "half"), {"is_nullable": False, "default_value": False})


def json_field(name, note, *, interface="input-code") -> Field:
    options = {"language": "json"} if interface == "input-code" else {}
    meta = _meta(note, interface, special=["cast-json"], options=options)
    return Field(name, "json", meta, {"is_nullable": True})


def tags(name, note) -> Field:
    return json_field(name, note, interface="tags")


def timestamp(name, note, *, special=None) -> Field:
    meta = _meta(note, "datetime", "half")
    if special:
        meta.update(special=[special], readonly=True, hidden=True)
    return Field(name, "timestamp", meta, {"is_nullable": True})


def user_stamp(name, special) -> Field:
    meta = _meta("Set by Directus.", "select-dropdown-m2o", "half", special=[special], readonly=True, hidden=True)
    return Field(name, "uuid", meta, {"is_nullable": True}, related="directus_users")


def many_to_one(name, related, note, *, width="half") -> Field:
    meta = _meta(note, "select-dropdown-m2o", width, special=["m2o"])
    return Field(name, "integer", meta, {"is_nullable": True}, related=related)


def image(name, note) -> Field:
    return Field(name, "uuid", _meta(note, "file-image", special=["file"]), {"is_nullable": True}, "directus_files")


@dataclass(frozen=True)
class Collection:
    name: str
    note: str
    fields: tuple[Field, ...]
    meta: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        primary = {
            "field": "id",
            "type": "integer",
            "meta": {"hidden": True, "readonly": True, "interface": "input"},
            "schema": {"is_primary_key": True, "has_auto_increment": True},
        }
        return {
            "collection": self.name,
            "meta": {"note": self.note, **self.meta},
            "schema": {},
            "fields": [primary, *(f.payload() for f in self.fields)],
        }


_STAMPS = (
    timestamp("date_created", "", special="date-created"),
    timestamp("date_updated", "", special="date-updated"),
    user_stamp("user_created", "user-created"),
    user_stamp("user_updated", "user-updated"),
)

LAYOUT: tuple[Collection, ...] = (
    Collection(
        CATEGORIES,
        "The site's sections. NewsPilot AI reads them and files each story idea under one.",
        (
            string("name", "Shown to readers.", width="half", required=True),
            string("slug", "Used in addresses, for example /politics/.", width="half", required=True, unique=True),
            text("description", "What belongs here, in your own words. Story ideas are matched against it."),
            text("intro", "An optional introduction shown at the top of the category page.", html=True),
            Field("sort", "integer", {"interface": "input", "hidden": True}, {"is_nullable": True}),
        ),
        {"sort_field": "sort", "display_template": "{{name}}"},
    ),
    Collection(
        AUTHORS,
        "Real people who take responsibility for articles. Never invent an author or their credentials.",
        (
            string("name", "Their real name.", width="half", required=True),
            string("slug", "Used in the author page address.", width="half", unique=True),
            string("role", "For example Editor, or Senior reporter.", width="half"),
            string("location", "Where they are based (optional).", width="half"),
            text("description", "A short bio, in their own words."),
            image("image", "A photo of them (optional)."),
            string("experience", "For example 'Ten years covering local government' (optional).", width="half"),
            string("alumni_of", "University or institute they graduated from. Leave empty if none.", width="half"),
            tags("expertise", "Topics they really know well."),
            tags("credentials", "Real degrees or certifications. Never invent these."),
            tags("previously", "Earlier roles or publications."),
        ),
        {"display_template": "{{name}}"},
    ),
    Collection(
        ARTICLES,
        "News articles. NewsPilot AI writes drafts here; publishing one (status 'published') is the editor's approval.",
        (
            string("status", "Draft until an editor publishes it.", width="half", required=True,
                   choices=("draft", "published", "archived"), default="draft"),
            string("title", "The headline.", required=True),
            string("slug", "Used in the article's address.", width="half", required=True, unique=True),
            many_to_one("category", CATEGORIES, "The section it is filed under."),
            many_to_one("author", AUTHORS, "The person who takes responsibility for it."),
            text("short_description", "A sentence or two under the headline (the standfirst)."),
            text("content", "The article.", html=True),
            tags("tags", "Topics, people and places it is about."),
            image("featured_image", "The main image. Only images you are licensed to use."),
            string("featured_image_alt", "Describe the image for readers who cannot see it.", width="half"),
            string("featured_image_credit", "Who made the image, and its licence.", width="half"),
            string("featured_image_licence_url", "The image's licence (set by NewsPilot AI for licensed images).",
                   width="half"),
            string("featured_image_source_url", "Where the image came from (its page).", width="half"),
            string("meta_title", "The title shown in search results, if different from the headline.", width="half"),
            text("meta_description", "The summary shown in search results."),
            boolean("noindex", "Hide this article from search engines and the sitemaps."),
            timestamp("published_at", "When it was first published."),
            timestamp("content_updated", "When its text last changed in a way readers should know about."),
            string("dateline", "Where it was reported from (optional).", width="half"),
            json_field("key_takeaways", 'Short points shown at the top: ["...", "..."].'),
            json_field("key_facts", 'A quick-facts box: {"facts": [{"label": "...", "value": "..."}]}.'),
            json_field("corrections", 'Corrections shown under the article: [{"date": "2026-11-04", "text": "..."}].'),
            boolean("is_sponsored", "Paid for by someone else (readers are told)."),
            boolean("has_affiliate_links", "Contains affiliate links (readers are told)."),
            many_to_one("redirect_to", ARTICLES, "Send readers to another article instead (for merged stories)."),
            json_field("sources", "The sources it was written from, credited to readers: "
                       '[{"title": "...", "url": "...", "outlet": "..."}].'),
            string("ai_disclosure", "What readers are told about how it was made and reviewed. Set by NewsPilot AI.",
                   width="half", choices=("human_reviewed", "not_human_reviewed")),
            Field(
                "review_checklist",
                "json",
                _meta(
                    "Tick each one before you publish: it is recorded as your approval.",
                    "select-multiple-checkbox",
                    special=["cast-json"],
                    options={"choices": [{"text": c.replace("_", " ").capitalize(), "value": c}
                                         for c in REVIEW_CHECKLIST]},
                    conditions=[{"name": "Required to publish", "rule": {"status": {"_eq": "published"}},
                                 "required": True}],
                ),
                {"is_nullable": True},
            ),
            json_field("quality", "The automated checks' summary for this text. Set by NewsPilot AI."),
            Field("newspilot_id", "uuid", _meta("The NewsPilot AI article this item belongs to.", "input", "half",
                                                readonly=True), {"is_nullable": True}),
            *_STAMPS,
        ),
        {"archive_field": "status", "archive_value": "archived", "unarchive_value": "draft", "versioning": True,
         "display_template": "{{title}}", "sort_field": None},
    ),
    Collection(
        PAGES,
        "Fixed pages such as About, Privacy and Corrections policy.",
        (
            string("title", "The page title.", required=True),
            string("slug", "Used in the address, for example privacy.", width="half", required=True, unique=True),
            text("content", "The page.", html=True),
            string("meta_title", "The title shown in search results, if different.", width="half"),
            text("meta_description", "The summary shown in search results."),
            timestamp("date_created", "", special="date-created"),
            timestamp("date_updated", "", special="date-updated"),
        ),
        {"display_template": "{{title}}"},
    ),
)  # fmt: skip


@dataclass
class Step:
    """One thing setup adds: a collection, a field or a relation."""

    kind: str  # collection, field, relation
    collection: str
    name: str
    payload: dict[str, Any]

    def __str__(self) -> str:
        return f"add {self.kind} {self.collection}" + (f".{self.name}" if self.kind != "collection" else "")


# A Directus shared by several sites (directus.site): every item carries its site, and addresses (slugs) need to
# be unique only within a site, so the layout drops the global uniqueness and the engine checks it per site.
SITE_FIELD = "site"
SITE_COLLECTIONS = (ARTICLES, CATEGORIES, AUTHORS, PAGES)


def _shared(c: Collection) -> Collection:
    if c.name not in SITE_COLLECTIONS:
        return c
    site = Field(SITE_FIELD, "string", _meta("The site this belongs to (set by NewsPilot AI).", "input", "half",
                                             hidden=True, readonly=True, required=True),
                 {"max_length": 63, "is_nullable": False, "is_indexed": True})  # fmt: skip
    fields = tuple(
        Field(f.name, f.type, f.meta, {**f.schema, "is_unique": False}, f.related) if f.schema.get("is_unique") else f
        for f in c.fields
    )
    return Collection(c.name, c.note, (*fields, site), c.meta)


def layout(shared: bool = False) -> tuple[Collection, ...]:
    return tuple(_shared(c) for c in LAYOUT) if shared else LAYOUT


def plan(existing: dict[str, set[str]], *, shared: bool = False) -> list[Step]:
    """What to add, given the collections that exist and their field names. Nothing is changed or removed."""
    steps: list[Step] = []
    for c in layout(shared):
        have = existing.get(c.name)
        if have is None:
            steps.append(Step("collection", c.name, c.name, c.payload()))
            new_fields = list(c.fields)
        else:
            new_fields = [f for f in c.fields if f.name not in have]
            steps += [Step("field", c.name, f.name, f.payload()) for f in new_fields]
        for f in new_fields:
            rel = f.relation(c.name)
            if rel:
                steps.append(Step("relation", c.name, f.name, rel))
    return steps
