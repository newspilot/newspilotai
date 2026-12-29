# NewsPilot AI

**Human-approved, source-cited news automation.**

NewsPilot AI watches the sources you choose, researches each story across several of them, drafts it in your house
style and checks it against those sources. **Nothing is published until an editor approves the final text.** It works
for any publisher, in any language and on any subject: what a site covers comes from its settings, not from code.

> **Status: 0.1.0, the first public release (alpha).** Everything below works and is tested, but expect rough edges,
> and read the [changelog](CHANGELOG.md) before upgrading. See the [roadmap](docs/roadmap.md) for what comes next.

## Try it on your computer

You need Docker (with Compose), Git and OpenSSL. These commands start the engine, its database, Directus, the
website and the admin panel, all reachable from your computer only:

```bash
git clone https://github.com/newspilot/newspilotai.git && cd newspilotai
```

```bash
./deploy/compose/local-env.sh my-site
```

```bash
docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env up -d --build
```

```bash
docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env exec web newspilot quickstart
```

Then open **http://localhost:8000/admin**. The step-by-step guide, with what to answer and how to follow a story from
idea to published article, is [docs/local.md](docs/local.md).

## What it does

```
feeds → story ideas → editor approves → research → draft → quality check → editor approves → published
```

1. **Finds story ideas** in the RSS and Atom feeds you add, and scores each for your readers. The best are sent to
   your editors in the admin panel or in Slack; the rest are skipped, with a reason you can see.
2. **Researches** each idea an editor approves: the original report plus independent coverage, one source per
   outlet. If there is not enough yet, it waits rather than writing a thin article.
3. **Writes the article** only from that research, in your site's language and house style, linking its sources.
4. **Checks it:** numbers that appear in no source, copying, over-long quotes, missing credit, and an AI review of
   every claim by a different model family from the writer. It fixes what it can; anything else is held for an
   editor, with the reasons. It also holds drafts that add nothing beyond the original report.
5. **Hands it to an editor** in Directus as a draft. Publishing it there, with the review checklist ticked, is the
   editor's approval. The website shows it within a minute.

Along the way it adds **licensed images** (with their licence and source stored), **internal links** between your
articles, and tells search engines about new pages with **IndexNow**.

## Features

| | |
|---|---|
| **Approval** | A person approves every final text by default. Auto-publish is opt-in, for the site or chosen categories, and labelled on the website. Story ideas always need a person |
| **Admin panel** | `/admin` on your site: a first-run setup wizard, a dashboard, story ideas, publishing settings, feeds and outlet rules, categories and authors, AI keys and models, people (admins and editors) |
| **Website** | A built-in news site: sections, articles, author pages, tags, search, structured data, sitemaps (including a news sitemap), RSS, light and dark themes, dates in your time zone |
| **Follow-up stories** | When a story develops, the article already published is updated (with an "Update:" paragraph) instead of a near-copy, and an editor approves the update |
| **Refresh an article** | Paste an article's address; fresh reporting makes it current, or it is left as it is when there is nothing new |
| **Newsletter** | A daily or weekly email of new articles through your own email provider, with double opt-in and one-click unsubscribe |
| **Slack** | Story ideas with Approve, Urgent and Reject buttons, and notices for editors (optional) |
| **Publishing limits** | Per day, per category, per source, minimum gap: your own settings, off by default, with guidance on how search engines treat mass-produced content |
| **Many sites** | One installation can run several sites, kept apart by PostgreSQL row-level security on every table |
| **Security** | Keys and tokens encrypted at rest, an append-only audit log, append-only article revisions and approvals, NewsPilot AI's own Directus user with only the access it needs |

## Principles

These are defaults the code enforces, not options you have to remember to turn on:

- **Human approval by default.** A person approves the final text, and the approver, the time and a checklist are
  recorded. Any regeneration resets the approval.
- **Auto-publish only by choice, and labelled.** A site can opt in, for the whole site or for chosen categories. A
  person still approves each story idea, every automated check must pass, and readers are told that a person did not
  review the final text.
- **Fail closed.** If a quality check or a licence check cannot give an answer, the article waits. It is never
  published "unchecked".
- **Sources, not scraping.** Every claim is traced to a source. The engine respects robots.txt and opt-outs, limits
  how much of any one source it quotes, and treats paywalled sources as links only.
- **Licensed images only.** Photos come only from sources with a machine-checked open licence, outlets you mark as
  press newsrooms, or your own uploads. Each one carries stored provenance. Without a licensed photo, an article gets
  a labelled illustration (never photorealistic, no people), and the engine keeps looking for a real photo.
- **Real bylines.** Articles name a real person who takes editorial responsibility. There are no synthetic personas.
- **No "publish at scale".** Drafts that add nothing new are held. Publishing limits are your own settings, off by
  default. The engine imposes no limit of its own.

## Install

| Way | Command | Guide |
|---|---|---|
| **On your computer** | `./deploy/compose/local-env.sh`, then `docker compose ... up` | [local.md](docs/local.md) |
| **Docker Compose on a server** | `docker compose -f deploy/compose/docker-compose.yml up -d` (engine, PostgreSQL, Directus, optional HTTPS) | [deploy.md](docs/deploy.md) |
| **Docker image** | `docker pull ghcr.io/newspilot/newspilotai:0.1.0` (amd64 and arm64, with signed build provenance and an SBOM) | [deploy.md](docs/deploy.md) |
| **Python package** | `pipx install newspilot` (or `uv tool install newspilot`, `pip install newspilot`) | [install.md](docs/install.md) |
| **One-click templates** | Coolify, Render, Railway, Heroku, a DigitalOcean Droplet | [deploy.md](docs/deploy.md) |
| **From source** | `pip install -e engine` | [install.md](docs/install.md) |

Every install needs PostgreSQL 16 or newer and a Directus. The Compose bundle and the templates include both.

## Documentation

| Guide | For |
|---|---|
| [Trying it on your computer](docs/local.md) | Every step, from nothing to a published article, on your own computer |
| [Deploying](docs/deploy.md) | Servers and hosts: Docker Compose, Coolify, Render, Railway, Heroku, DigitalOcean |
| [Installing](docs/install.md) | The Python package, running from source, and the command line |
| [The admin panel](docs/admin.md) | Signing in, roles, and every page |
| [Publishing with Directus](docs/directus.md) | The layout, editors' approval, updates as versions |
| [The website](docs/website.md) | What it shows, and what stays private |
| [The newsletter](docs/newsletter.md) | Email, sign-up, and sending |
| [Slack](docs/slack.md) | Approving story ideas in Slack |
| [The articles API](docs/api.md) | Published articles as JSON, for n8n and your own apps |
| [Images](docs/images.md) | Licensed photos, press images and illustrations |
| [Settings](docs/settings.md) | Every setting, and why there are few |
| [The database](docs/database.md) | Roles, row-level security, the master key, backups |
| [Architecture](docs/architecture.md) | How it all works |
| [Roadmap](docs/roadmap.md) | What comes next |

## Open source and the hosted service

NewsPilot AI is one engine with two editions. This repository is the open-source edition, and it is complete for
running your own site: every step of the pipeline and every quality gate is here.

| | Open source (this repository, AGPL-3.0) | Hosted service (separate, not in this repository) |
|---|---|---|
| Pipeline and quality gates | All of it | The same engine |
| Admin | The admin panel | A fuller admin, with plans, billing and team features |
| Publishing | A built-in website, and Directus | Also WordPress, Ghost and Webflow connectors, a WordPress plugin, themes and custom domains |
| For developers | A read-only articles API, an n8n node, the database and the command line | Also webhooks |
| Models | You choose them | Chosen and tested by NewsPilot AI |

## How it is organised

| Path | What |
|---|---|
| `engine/` | The Python engine (the `newspilot` package): storage, pipeline, quality gates, worker, admin panel, website |
| `deploy/` | Docker Compose, one-click templates and their helpers |
| `n8n/` | The n8n community node `n8n-nodes-newspilot`, for the articles API (MIT licence) |
| `docs/` | Guides and design documents |

Everything a single site needs, including every quality gate, is open source. Subject-specific behaviour (sections,
prompts, house style) lives in each site's settings, never in the core; a check in CI keeps the core subject-neutral.

## Development

Requirements: Python 3.12 or newer, and PostgreSQL 16 or newer.

```bash
cd engine && python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```

```bash
ruff check . && pytest
```

The database tests need a PostgreSQL superuser URL in `NEWSPILOT_TEST_ADMIN_URL`. Each test run creates and drops its
own database and roles. Without the variable, those tests are skipped. [database.md](docs/database.md) has a Docker
Compose file for a development database.

## Licence

NewsPilot AI is licensed under the [GNU Affero General Public License v3.0](LICENSE) (`AGPL-3.0-only`). Under the
AGPL, if you run a modified version as a network service, you must offer its source code to that service's users. See
[`NOTICE`](NOTICE).

Contributions are welcome under the [Contributor Licence Agreement](CLA.md); see [`CONTRIBUTING.md`](CONTRIBUTING.md).
To report a security problem, see [`SECURITY.md`](SECURITY.md).
