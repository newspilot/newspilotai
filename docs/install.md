# Installing NewsPilot AI

NewsPilot AI is **pre-alpha**. Today the engine provides the storage layer (tenancy, encrypted secrets, the
approval workflow, publishing settings) and an administration command line. The pipeline that finds and drafts
stories is in place. The worker, the simple admin panel, the built-in website and the Directus connector are being
built now; see the [roadmap](roadmap.md).

## Ways to run it

| Way | You run | Best for | Status |
|---|---|---|---|
| [From source](#from-source) | `git clone` and `pip install -e engine` | contributors and early testers | **Available now** |
| Python package | `pipx install newspilot`, `uv tool install newspilot` or `pip install newspilot` | Python users, servers without Docker | Planned: first release |
| Docker image | `docker build -t newspilotai .` now; `docker pull ghcr.io/newspilot/newspilotai:<version>` from the first release | most self-hosters | **Available now** (build it); published images: first release |
| Docker Compose | `docker compose -f deploy/compose/docker-compose.yml up -d` (engine, PostgreSQL and Directus) | a single-server install | **Available now** ([`deploy.md`](deploy.md)) |
| One-click templates | Coolify (`deploy/coolify/newspilotai.yaml`), then Railway, Render and DigitalOcean | publishers who do not want a terminal | Coolify: from the Git repository now, the template after the first release; others planned |
| Dev container / Codespaces | "Open in GitHub Codespaces" | trying it, or contributing, without installing anything | Planned |
| Helm chart | `helm install` | Kubernetes operators | Later, if there is demand |

Every release will be versioned, with a changelog. Docker images will be built by GitHub Actions from the tagged
source, with signed build provenance and a software bill of materials, so you can check that an image matches the
code. The commands in the table use names that are planned and not yet published. Until a release exists, install
from source.

If you would rather not host it yourself, a hosted service is planned. It runs the same engine and adds CMS
connectors (WordPress, Ghost, Webflow), an articles API and webhooks. Those are not part of this repository.

## From source

Requirements: Git, Python 3.12 or newer, and PostgreSQL 16 or newer.

```bash
git clone https://github.com/newspilot/newspilotai.git
cd newspilotai/engine
python -m venv .venv && . .venv/bin/activate
pip install -e .
newspilot --help
```

Then set up the database (two roles: one that owns the tables, one the engine connects as). See
[database.md](database.md) for the commands.

```bash
export NEWSPILOT_MIGRATION_DATABASE_URL=postgresql://newspilot_owner:<owner password>@localhost:5432/newspilot
export NEWSPILOT_DATABASE_URL=postgresql://newspilot_app:<app password>@localhost:5432/newspilot
export NEWSPILOT_MASTER_KEY=$(newspilot secret new-master-key)   # store this safely; it decrypts your keys

newspilot db upgrade
newspilot tenant create my-site "My Site"
newspilot secret set my-site openrouter.api_key # prompts for the value; it is never echoed
newspilot setting list my-site                  # publishing settings, with help text
newspilot source add my-site https://example.org/feed.xml --name "Example"
newspilot outlet set my-site paywalled.example link_only   # cite and link, never use the text
newspilot scout run my-site                     # read the feeds now and create leads
newspilot setting set my-site site.audience "What the site covers, and for whom"
newspilot category set my-site local "Local" --description "News from the city and nearby"
newspilot score run my-site                     # score new ideas (needs an OpenRouter key)
newspilot lead list my-site                     # the shortlist, best first
newspilot secret set my-site exa.api_key        # news search for research (or NEWSPILOT_EXA_API_KEY)
newspilot research run my-site <lead id>        # gather sources for an approved idea
newspilot draft run my-site <lead id>           # write and line-edit the article
newspilot check run my-site <article id>        # quality check: fix, then send to review or hold
newspilot worker run                            # or let the worker do all of the above, on a schedule
```

Keep the master key in your host's secret manager or a git-ignored env file, never in the repository. Back it up
separately from the database: without it, the stored keys cannot be decrypted.

## Running it day to day

Run the worker as a long-running process next to the database. It does the scouting, scoring, research, drafting
and checks for every site, on its own schedule:

```bash
newspilot worker run              # a pass every minute; stops cleanly on Ctrl+C or SIGTERM
newspilot worker once my-site     # or a single pass, for testing
```

On a host such as Coolify, use `newspilot worker run` as the start command, with the same environment variables.
You can run more than one worker: a site is only ever worked on by one of them at a time.

To approve story ideas in Slack, also run the web process at a public HTTPS address, with the same environment
variables. [`slack.md`](slack.md) has the steps:

```bash
newspilot serve                   # Slack button clicks, on port 8000
```

To publish, connect the site's Directus. [`directus.md`](directus.md) has the steps:

```bash
newspilot setting set my-site directus.url https://cms.example.com
```

```bash
newspilot directus setup my-site --apply   # adds the layout and a demo author; asks for an admin token once
```

```bash
newspilot secret set my-site directus.token
```

The same web process serves the site's website once it has a domain ([`website.md`](website.md)):

```bash
newspilot tenant domain my-site news.example.com
```

The admin panel is at `/admin` on that address. Create its first admin ([`admin.md`](admin.md)):

```bash
newspilot user add my-site you@example.com "Your Name" --role admin
```

## A development database with Docker

`deploy/dev/docker-compose.yml` starts PostgreSQL with both roles already created:

```bash
cp deploy/dev/.env.example deploy/dev/.env        # then put your own passwords in .env
docker compose -f deploy/dev/docker-compose.yml --env-file deploy/dev/.env up -d
```

It listens on `127.0.0.1:5432` only. It is for development, not production.

## Updating

From source: `git pull`, then `pip install -e .` and `newspilot db upgrade`. Migrations run in place and keep
your data. Read the release notes before upgrading across a version that lists breaking changes.

## Getting help

Open an issue on GitHub for bugs and questions. Report security problems privately, as described in
[SECURITY.md](../SECURITY.md).
