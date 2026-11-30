# Changelog

All notable changes to NewsPilot AI. Versions follow [semantic versioning](https://semver.org); while the version is
0.x, a minor version may include breaking changes, and they are listed here.

## 0.2.0

- **A Directus shared by several sites** (operator setting `directus.site`): each site's articles, categories,
  authors and pages are tagged and read only by that site, its files go in a folder of its own, and addresses need to
  be unique only within a site. `newspilot directus setup` adds the shared layout when the setting is on.
- **Approval outside Directus** (operator setting `directus.review = outside`): drafts stay in the engine, and
  Directus receives only approved articles; approved updates change the live item.
- NewsPilot AI's own Directus user may now read and create folders (one per site in a shared Directus). Run
  `newspilot directus user` again to give an existing user this access.
- The Directus guide explains the limits of a Directus 12 without a licence (3 people in the app, no custom
  permission rules).

## 0.1.0

The first public release: the whole engine for running a news site on your own server, with a person approving what
is published.

### The pipeline

- **Scouting:** RSS and Atom feeds, read with a safe fetcher (public addresses only, robots.txt respected), with
  outlet rules: allow, block, or link only (cite and link, never use the text).
- **Scoring:** story ideas scored for the site's readers; the best are shortlisted, the rest skipped with a reason.
- **Approval of ideas** in Slack (Approve, Urgent, Reject) or in the admin panel.
- **Research:** the original report plus independent coverage, one source per outlet; a story waits for more
  coverage rather than becoming a thin article.
- **Drafting:** written only from the research, then line-edited; links only to the sources.
- **Quality gate:** code checks (numbers, copying, quote length, crediting) and an AI review by a different model
  family; problems are fixed or the article is held. It fails closed.
- **Information-gain hold:** drafts that add nothing beyond the original report are held.
- **Images:** licensed photos with stored provenance, press images from outlets you mark, or a labelled
  illustration (never photorealistic, no people).
- **Follow-up stories:** a new development of a recently published story updates that article (with an "Update:"
  paragraph), checked against the old and new sources.
- **Refreshing an article:** paste an article's address in the admin panel; fresh reporting makes it current, or it
  is left as it is when there is nothing new.

### Publishing

- **Directus:** one global layout (`newspilot directus setup`); drafts for editors, and publishing in Directus is
  the editor's approval, with a checklist. Updates to live articles wait as Directus content versions until an editor
  promotes them.
- **Approval modes:** a person approves every final text by default; auto-publish is opt-in, for the site or chosen
  categories, and labelled on the website.
- **Publishing limits** (per day, per category, per source, minimum gap): your own settings, off by default.
- **A built-in website:** sections, articles, authors, tags, search, structured data, sitemaps (including a news
  sitemap), RSS and `llms.txt`, light and dark themes, dates in the site's time zone.
- **Internal links** in new articles and backlinks from older ones; **IndexNow** pings for new and changed pages.
- **A newsletter:** a daily or weekly email of new articles, through your own SMTP server, with double opt-in and
  one-click unsubscribe.

### Running it

- **The admin panel** at `/admin`: a first-run setup wizard, the dashboard, story ideas, publishing, feeds and
  outlets, categories and authors, refreshing an article, the newsletter, the site and website, connections, AI keys,
  models and people (admins and editors).
- **`newspilot quickstart`:** a site, its first admin and its Directus in one step, with NewsPilot AI's own Directus
  user given only the access it needs.
- **Multi-site storage** with PostgreSQL row-level security on every table, encrypted secrets, an append-only audit
  log and append-only revisions and approvals.
- **The worker** runs every site's pipeline on a schedule, with retries; several workers can run at once.
- **Install:** the Python package (`pipx install newspilot`), a Docker image for amd64 and arm64 with signed build
  provenance and an SBOM, a Docker Compose bundle (engine, PostgreSQL, Directus, optional HTTPS with Caddy and an
  optional test mail server), and templates for Coolify, Render, Railway, Heroku and a DigitalOcean Droplet.
- **One-user database mode** for hosts that give you a single database user (with a warning in the admin panel).
