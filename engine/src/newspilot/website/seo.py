# SPDX-License-Identifier: AGPL-3.0-only
"""Search-engine markup: structured data (schema.org JSON-LD), sitemaps, the news sitemap, RSS, robots.txt and
llms.txt. Everything here describes only what is published, and nothing a reader cannot see on the page."""

from __future__ import annotations

import datetime as dt
import email.utils
from typing import Any
from xml.sax.saxutils import escape

from newspilot.website.content import Person, Section, Story, Summary

NEWS_SITEMAP_HOURS = 48  # Google News: only articles from the last two days
NEWS_SITEMAP_MAX = 1000
SITEMAP_MAX = 50000


def iso(value: dt.datetime | None) -> str | None:
    return value.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z") if value else None


def image_url(site, file_id: str | None, width: int = 1280) -> str | None:
    return f"{site.base_url}/media/{file_id}?w={width}" if file_id else None


def organization(site) -> dict[str, Any]:
    org: dict[str, Any] = {"@type": "NewsMediaOrganization", "@id": f"{site.base_url}/#publisher",
                           "name": site.publisher, "url": f"{site.base_url}/"}  # fmt: skip
    if site.logo:
        org["logo"] = {"@type": "ImageObject", "url": image_url(site, site.logo, 640)}
    if getattr(site, "about", ""):
        org["description"] = " ".join(site.about.split())[:500]
    contact = getattr(site, "contact", "")
    if contact and "@" in contact and " " not in contact:
        org["email"] = contact
    elif contact.startswith("https://"):
        org["contactPoint"] = {"@type": "ContactPoint", "url": contact}
    if getattr(site, "about", ""):
        org["publishingPrinciples"] = f"{site.base_url}/about"
    return org


def about_page(site) -> dict[str, Any]:
    page = {"@type": "AboutPage", "url": f"{site.base_url}/about", "name": f"About {site.name}",
            "about": {"@id": f"{site.base_url}/#publisher"}}  # fmt: skip
    return graph(organization(site), page, breadcrumbs(site, [("About", "/about")]))


def website(site) -> dict[str, Any]:
    return {
        "@type": "WebSite", "@id": f"{site.base_url}/#website", "name": site.name, "url": f"{site.base_url}/",
        "inLanguage": site.language, "publisher": {"@id": f"{site.base_url}/#publisher"},
        "potentialAction": {"@type": "SearchAction", "target": f"{site.base_url}/search?q={{query}}",
                            "query-input": "required name=query"},
    }  # fmt: skip


def person(site, p: Person) -> dict[str, Any]:
    out: dict[str, Any] = {"@type": "Person", "name": p.name, "url": f"{site.base_url}{p.path}"}
    if p.role:
        out["jobTitle"] = p.role
    if p.bio:
        out["description"] = p.bio
    if p.image:
        out["image"] = image_url(site, p.image, 640)
    if p.alumni_of:
        out["alumniOf"] = {"@type": "EducationalOrganization", "name": p.alumni_of}
    if p.expertise:
        out["knowsAbout"] = p.expertise
    return out


def breadcrumbs(site, trail: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i, "name": name, "item": f"{site.base_url}{path}"}
            for i, (name, path) in enumerate([("Home", "/"), *trail], start=1)
        ],
    }


def graph(*nodes: dict[str, Any]) -> dict[str, Any]:
    return {"@context": "https://schema.org", "@graph": [n for n in nodes if n]}


def article(site, story: Story) -> dict[str, Any]:
    url = f"{site.base_url}{story.path}"
    node: dict[str, Any] = {
        "@type": "NewsArticle", "@id": f"{url}#article", "headline": story.title[:110],
        "description": story.meta_description or story.standfirst or None, "url": url, "mainEntityOfPage": url,
        "datePublished": iso(story.published_at), "dateModified": iso(story.modified),
        "inLanguage": site.language, "publisher": {"@id": f"{site.base_url}/#publisher"},
        "isAccessibleForFree": True,
    }  # fmt: skip
    if story.image:
        node["image"] = [image_url(site, story.image, w) for w in (1920, 1280)]
    if story.author:
        node["author"] = [person(site, story.author)]
    if story.section:
        node["articleSection"] = story.section.name
    if story.tags:
        node["keywords"] = story.tags
    if story.dateline:
        node["locationCreated"] = {"@type": "Place", "name": story.dateline}
    trail = [(story.section.name, story.section.path)] if story.section else []
    return graph(organization(site), node, breadcrumbs(site, [*trail, (story.title, story.path)]))


def collection(site, name: str, path: str, items: list[Summary], description: str = "") -> dict[str, Any]:
    page = {"@type": "CollectionPage", "name": name, "url": f"{site.base_url}{path}",
            "description": description or None, "isPartOf": {"@id": f"{site.base_url}/#website"}}  # fmt: skip
    return graph(organization(site), page, breadcrumbs(site, [(name, path)]))


def home(site) -> dict[str, Any]:
    return graph(organization(site), website(site))


def profile(site, p: Person) -> dict[str, Any]:
    page = {"@type": "ProfilePage", "url": f"{site.base_url}{p.path}", "mainEntity": person(site, p)}
    return graph(organization(site), page, breadcrumbs(site, [(p.name, p.path)]))


# ── machine-readable files ──────────────────────────────────────────────────────────────────────────────────


def robots(site) -> str:
    return (
        "User-agent: *\nAllow: /\nDisallow: /search\nDisallow: /media/\n\n"
        f"Sitemap: {site.base_url}/sitemap.xml\nSitemap: {site.base_url}/news-sitemap.xml\n"
    )


def _listable(items: list[Summary]) -> list[Summary]:
    return [s for s in items if not s.noindex and not s.redirected]


def sitemap(site, items: list[Summary], sections: list[Section], people: list[Person], pages: list[dict]) -> str:
    urls: list[tuple[str, str | None]] = [("/", iso(items[0].modified) if items else None)]
    urls += [(s.path, None) for s in sections]
    urls += [(p.path, None) for p in people]
    urls += [(f"/legal/{p['slug']}", p.get("date_updated") or p.get("date_created")) for p in pages]
    urls += [(s.path, iso(s.modified)) for s in _listable(items)]
    rows = []
    for path, lastmod in urls[:SITEMAP_MAX]:
        mod = f"<lastmod>{escape(lastmod)}</lastmod>" if lastmod else ""
        rows.append(f"<url><loc>{escape(site.base_url + path)}</loc>{mod}</url>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "\n".join(rows) + "\n</urlset>\n")  # fmt: skip


def news_sitemap(site, items: list[Summary], now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now(dt.UTC)
    recent = [
        s for s in _listable(items) if s.published_at and now - s.published_at <= dt.timedelta(hours=NEWS_SITEMAP_HOURS)
    ]
    rows = [
        f"<url><loc>{escape(site.base_url + s.path)}</loc><news:news><news:publication>"
        f"<news:name>{escape(site.name)}</news:name><news:language>{escape(site.language)}</news:language>"
        f"</news:publication><news:publication_date>{iso(s.published_at)}</news:publication_date>"
        f"<news:title>{escape(s.title)}</news:title></news:news></url>"
        for s in recent[:NEWS_SITEMAP_MAX]
    ]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">\n'
            + "\n".join(rows) + "\n</urlset>\n")  # fmt: skip


def rss(site, items: list[Summary]) -> str:
    entries = []
    for s in items:
        url = escape(site.base_url + s.path)
        date = email.utils.format_datetime(s.published_at) if s.published_at else ""
        entries.append(
            f'<item><title>{escape(s.title)}</title><link>{url}</link><guid isPermaLink="true">{url}</guid>'
            + (f"<pubDate>{date}</pubDate>" if date else "")
            + (f"<description>{escape(s.standfirst)}</description>" if s.standfirst else "")
            + (f"<category>{escape(s.section.name)}</category>" if s.section else "")
            + (f"<dc:creator>{escape(s.author.name)}</dc:creator>" if s.author else "")
            + "</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>'
        f"<title>{escape(site.name)}</title><link>{escape(site.base_url)}/</link>"
        f"<description>{escape(site.description or site.name)}</description>"
        f"<language>{escape(site.language)}</language>"
        f'<atom:link href="{escape(site.base_url)}/feed.xml" rel="self" type="application/rss+xml"/>'
        + "".join(entries) + "</channel></rss>\n"
    )  # fmt: skip


def llms_txt(site, items: list[Summary], sections: list[Section], pages: list[dict]) -> str:
    """A plain summary of the site for AI tools (llmstxt.org)."""
    lines = [f"# {site.name}", ""]
    if site.description:
        lines += [f"> {' '.join(site.description.split())}", ""]
    if sections:
        lines += ["## Sections", ""]
        lines += [f"- [{s.name}]({site.base_url}{s.path})" + (f": {s.description}" if s.description else "")
                  for s in sections]  # fmt: skip
        lines.append("")
    listed = _listable(items)[:50]
    if listed:
        lines += ["## Latest articles", ""]
        lines += [f"- [{s.title}]({site.base_url}{s.path})"
                  + (f": {' '.join(s.standfirst.split())}" if s.standfirst else "")
                  for s in listed]  # fmt: skip
        lines.append("")
    if pages:
        lines += ["## About", ""]
        lines += [f"- [{p['title']}]({site.base_url}/legal/{p['slug']})" for p in pages]
        lines.append("")
    if getattr(site, "about", ""):
        lines += ["## About the publisher", "", " ".join(site.about.split()), f"{site.base_url}/about", ""]
    lines += [f"Feed: {site.base_url}/feed.xml", ""]
    return "\n".join(lines)
