# n8n-nodes-newspilot

n8n community nodes for [NewsPilot AI](https://github.com/newspilot/newspilotai), the open-source newsroom engine
that finds stories, researches them, drafts articles and publishes them once an editor approves.

With these nodes, an n8n workflow can start whenever your self-hosted NewsPilot AI site publishes, updates or takes
down an article, and read its published articles: to post them to social networks, send them to another CMS or a
chat, add them to a spreadsheet, and so on.

The nodes only **read**. They can't write, approve or publish anything, so every article still goes through the
approval you set in NewsPilot AI.

[Installation](#installation) · [Credentials](#credentials) · [Nodes](#nodes) · [Compatibility](#compatibility) ·
[Usage](#usage) · [Resources](#resources)

## Installation

Follow the [installation guide](https://docs.n8n.io/integrations/community-nodes/installation/) in the n8n
community nodes documentation: in n8n, open **Settings → Community nodes → Install** and enter
`n8n-nodes-newspilot`.

## Credentials

You need a NewsPilot AI site (version 0.1.7 or later) with its website's domain set, and an API key.

1. In your site's admin panel, open **Setup → API** (admins only) and make a key, for example named "n8n". Copy it:
   it's shown once.
2. In n8n, create a **NewsPilot AI API** credential:
   - **Site Address**: your site's address, such as `https://news.example.com` (the domain set under
     **Connections**).
   - **API Key**: the key, starting with `npk_`.

n8n checks the credential by reading your site's details. Revoke the key in the admin panel to stop n8n's access at
once.

## Nodes

### NewsPilot AI Trigger

Starts the workflow when something happens to an article. Choose one or more events:

| Event | When |
|---|---|
| Article Published | An article goes live (for the first time, or again after being taken down) |
| Article Updated | Readers would see something new: an approved new version, another section, byline or image |
| Article Taken Down | An article is taken down. The item has the article's `id` and no other article fields |

Each item is the article, with `event`, `eventAt` and `cursor` added. The trigger polls the site's changes feed on
n8n's polling schedule (every minute by default). When you switch the workflow on, it starts from that moment;
earlier articles aren't sent. A manual test run shows the most recent matching change, so you have data to map.

### NewsPilot AI

| Resource | Operation | What it returns |
|---|---|---|
| Article | Get Many | Published articles, newest first (Return All, or up to a limit) |
| Article | Get | One published article by its ID |
| Site | Get | The site's name, language, time zone, sections and authors |

An article has: `id`, `slug`, `title`, `standfirst`, `body_html`, `language`, `section`, `author`, `image` (with
`url`, `alt`, `credit` and licence details), `sources`, `published_at`, `updated_at`, `reviewed_by_editor`,
`disclosure` and `url`. The full description is in NewsPilot AI's
[API documentation](https://github.com/newspilot/newspilotai/blob/main/docs/api.md).

## Compatibility

Needs NewsPilot AI 0.1.7 or later, and n8n with community nodes. Built and checked with the `@n8n/node-cli` 1.7
tooling.

## Usage

- **Show the disclosure.** If you republish articles elsewhere, include `disclosure` (how the article was written
  and reviewed) and the image's `credit`: the licence of most photos requires it.
- **Limits.** Each key can make up to 1,200 requests an hour. The trigger makes one request per poll when nothing
  has changed.
- **Errors** come back with NewsPilot AI's reason, for example a revoked key (401) or too many requests (429).

## Resources

- [n8n community nodes documentation](https://docs.n8n.io/integrations/#community-nodes)
- [NewsPilot AI's articles API](https://github.com/newspilot/newspilotai/blob/main/docs/api.md)
- [NewsPilot AI on GitHub](https://github.com/newspilot/newspilotai)

## Licence

MIT. NewsPilot AI itself is licensed under AGPL-3.0.
