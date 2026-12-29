# The articles API

A read-only API that gives your site's published articles as JSON: for automation tools such as
[n8n](#n8n), and for your own apps and other websites. `newspilot serve` answers it at `/api/v1` on your site's own
address (the domain set in **Connections**), for example `https://news.example.com/api/v1`.

A key can read published articles and nothing else. There is no way to write, approve or publish through the API, so
every article still goes through the approval you set.

## Keys

An admin makes keys in the admin panel, under **Setup → API**. Give each tool its own key, so you can revoke one
without stopping the others; a site can have up to 10. A key is shown once, when it's made: copy it then. Only a
hash of it is kept, with its first characters so you can tell keys apart. Revoking a key refuses it at once. Making
and revoking keys is recorded in the audit log.

Send the key in a header with every request:

```
Authorization: Bearer npk_...
```

Keep keys on a server or in your automation tool. The API sends no CORS headers, so a web page can't call it from a
reader's browser, where anyone could copy the key. Each key can make up to 1,200 requests an hour.

## Endpoints

| Request | Answer |
|---|---|
| `GET /api/v1/site` | The site: `id`, `name`, `language`, `timezone`, `sections` and `authors` (each `slug` and `name`), and `url` |
| `GET /api/v1/articles?page=1&limit=20` | `{"articles": [...], "page": 1, "more": false}`: published articles, newest first. `limit` is at most 50 |
| `GET /api/v1/articles/<id>` | One article, or 404 if it was never published or has been taken down |
| `GET /api/v1/changes?after=0&limit=50` | What changed after a cursor, oldest first (see below) |

An article:

```json
{
  "id": "6f1c...",
  "slug": "riverside-housing-budget-passes",
  "title": "Riverside housing budget passes",
  "standfirst": "The council approved...",
  "body_html": "<p>...</p>",
  "language": "en",
  "section": {"slug": "city", "name": "City"},
  "author": {"slug": "jane-doe", "name": "Jane Doe"},
  "image": {"url": "https://news.example.com/media/...", "width": 1600, "height": 900, "alt": "...",
            "credit": "...", "licence": "CC BY 4.0", "licence_url": "...", "source_url": "...", "ai": false},
  "sources": [{"url": "https://...", "outlet": "Example Times", "title": "..."}],
  "published_at": "2026-12-29T09:30:00Z",
  "updated_at": "2026-12-29T11:02:00Z",
  "reviewed_by_editor": true,
  "disclosure": "This article was written with AI, then read and approved by an editor before it was published.",
  "url": "https://news.example.com/city/riverside-housing-budget-passes"
}
```

`section`, `author` and `image` can be `null`. If you show articles somewhere else, show the `disclosure` too, and
the image's `credit`: the licence of most photos requires it.

What the API returns is what the engine published: the version that was approved and published, never a draft or an
edit waiting for approval. Articles added straight in Directus, and edits made there, aren't in it; Directus's own
API has those.

## The changes feed

`/api/v1/changes` says what was published, updated or taken down, so a tool can keep a copy in step without
reading every article each time:

```json
{
  "changes": [
    {"cursor": "41", "type": "article.published", "id": "6f1c...", "at": "2026-12-29T09:30:05Z", "article": {...}},
    {"cursor": "42", "type": "article.unpublished", "id": "a2b9...", "at": "2026-12-29T10:00:00Z", "article": null}
  ],
  "next": "42",
  "more": false
}
```

Start with `after=0`, keep `next`, and ask again with `after=<next>`; when `more` is true, ask again straight away.
Each article appears once, in its latest state. An article is "updated" when readers would see something different:
a new approved version, another section, byline or image.

## Errors

Errors are JSON, `{"error": "..."}`, with the reason in plain words: 401 for a missing, wrong or revoked key, 429
for too many requests, 404 for an article that isn't live or an address no site uses, 400 for a bad cursor.

## n8n

The `n8n-nodes-newspilot` community node (in this repository's [`n8n/`](../n8n) folder) uses this API. In n8n,
install it from **Settings → Community nodes**, then make a **NewsPilot AI API** credential with your site's address
and a key. Its trigger, **On new or updated article**, polls the changes feed; its actions get the site, list
articles and get one article.
