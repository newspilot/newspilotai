# Roadmap

Each phase ends with an evidence gate: the next phase starts only once the previous one has shown it works.

## Phase 0: prove the engine (now)

- Repository foundations: licence, CI, secret scanning, the subject-neutrality check
- Tenancy core: schema, row-level security, `TenantContext`, encrypted secrets, append-only audit log
- Pipeline tables and the approval state machine, with "human" (default) and opt-in "auto" publishing modes
- Usage and cost recorded per article (no spending caps), and model routing with a pluggable router
- Publishing limits as optional site settings, with help text (no limits in code)
- Pipeline steps: scout (done: sources, outlet rules, safe fetcher), score (done), research (done), draft (done), quality gate and information-gain hold (done)
- The worker: one process runs every site's steps on a schedule, with retries (done)
- Slack approvals: story ideas posted with Approve, Urgent and Reject buttons, and `newspilot serve` for the clicks (done)
- Licensed-image pipeline with stored provenance, labelled AI illustrations and a backfill (done)
- Publishing: a Directus connector with one global layout, authors and bylines, and approval by publishing in
  Directus (done); a built-in simple website that shows Directus's published articles (done)
- A simple admin panel: status, story ideas, sources, categories and authors, settings, connections, AI keys and
  models, and people with their own accounts (done)
- Internal links in new articles and backlinks from older ones, and IndexNow pings (done)
- A site time zone for the dates readers and editors see (done)
- Follow-up stories: new reports about a published story update it, reviewed as a Directus version (done)
- Refreshing an article on request: fresh reporting makes an older article current, with the same checks (done)
- A newsletter: a daily or weekly digest by email, with double opt-in and one-click unsubscribe (done)
- An evaluation suite: frozen source items with deterministic checks and an LLM judge, run on every prompt or
  model change

**Gate:** real publications running on the engine. The test is 100+ approved articles, a measured cost per
article, and healthy search indexing with no manual actions.

## Phase 1: first public release

- **Python package** on PyPI (`pipx install newspilot`, `uv tool install newspilot`), published from GitHub
  Actions with trusted publishing (no stored tokens) (workflow done; published on the first version tag)
- **Docker image** on GitHub Container Registry, multi-architecture, with signed build provenance and an SBOM
  (Dockerfile and publishing workflow done; published on the first version tag)
- **Docker Compose** bundle: engine, PostgreSQL and Directus in one command (done)
- **One-click templates:** Coolify, Railway, Render, Heroku and a DigitalOcean Droplet (done)
- **`newspilot quickstart`** and a step-by-step guide for trying it on your own computer (done)
- **Dev container** for GitHub Codespaces
- Versioned releases with a changelog (done, from 0.1.0); documentation (done); published evaluation results; the
  CLA process opened to outside contributors

## Phase 2 onwards

Bring-your-own keys checked on save; social repackaging; plugins for structured story templates;
and a Helm chart if there is demand.

CMS connectors (WordPress, Ghost, Webflow, a WordPress plugin) and webhooks are part of the hosted service, not this
repository. The read-only articles API and its n8n node are here ([api.md](api.md)).

## Never

"Unlimited articles"; auto-publish by default (it is opt-in, per site or category, and labelled); synthetic or fake bylines; photorealistic AI images of real
people or events; fetching content past paywalls; the same story pushed across several sites owned by one
client.
