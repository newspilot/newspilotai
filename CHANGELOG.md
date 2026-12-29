# Changelog

All notable changes to NewsPilot AI. Versions follow [semantic versioning](https://semver.org); while the version is
0.x, a minor version may include breaking changes, and they are listed here.

## 0.1.7

- **Articles API (read-only):** `newspilot serve` now answers `/api/v1` on the site's address with the site's
  published articles as JSON: the site, a list of articles, one article, and a changes feed (published, updated,
  taken down) for automation tools. The JSON matches NewsPilot AI Cloud's API. Admins make and revoke keys in the
  admin panel (**Setup → API**); a key is shown once, only its hash is kept, it can only read published articles, and
  each key can make up to 1,200 requests an hour. See [docs/api.md](docs/api.md).
- **n8n node:** `n8n-nodes-newspilot`, in the new `n8n/` folder, uses the API: a trigger for new or updated articles,
  and actions to get the site, list articles and get one article.
- **Database:** migration 0019 adds `api_keys` and `article_feed`, both with row-level security. Run
  `newspilot db upgrade` (Docker Compose and the one-click templates run it on deploy).
- A category can no longer use the slug `api`, which the API's addresses use.

## 0.1.6

- **Clearer line edit:** the line-edit step now also cuts the sentence patterns that read as machine-written, not
  only stock words: "not just X, but Y" contrasts with a claim nobody made, closing lines that repeat the paragraph,
  inflated significance ("marks a pivotal moment"), "serves as" or "boasts" for "is" or "has", trailing "-ing"
  commentary, and first sentences that repeat their heading. It keeps every fact, as before, and keeps any real
  contrast or consequence. The patterns are adapted from Humanizer (github.com/blader/humanizer, MIT). No new
  AI call: the same step, with clearer instructions.

## 0.1.5

- **Security:** requires `cryptography` 50 or newer (up to 51), which fixes PYSEC-2026-3552, PYSEC-2026-3553 and
  PYSEC-2026-3554 in the library that encrypts each site's stored keys and connections. Nothing else changes.

## 0.1.4

- **No notes in the copy:** the automatic fix sometimes replaced an unsupported detail with a note about it ("The
  sources do not specify..."), which then cost another fix round to remove. The fix prompt now asks for reader copy
  only and lets the model remove a paragraph (`<p>`) with nothing supportable left; a fix that adds such a note is
  rejected; and the code checks treat a note about the sources or to an editor ("Editor's note") as a must-fix
  problem in its paragraph, whichever step wrote it. Reporting on sources ("sources close to the board did not
  comment", "reports differ") is not affected. Checks are recorded as version 2.

## 0.1.3

- **Source links:** an article must link at least one of its sources, and drafts sometimes named the outlet they
  drew on ("the Ledger reported") without linking it, which held the article. The quality check now links that
  mention itself, in code: the first place the article names a source's outlet (the original report first, never in
  a heading or an existing link) becomes a link to that source's page, saved as a "quality_fix" revision. It costs no
  AI call and is not a fix round. An article that names no source is still held.
- A link to a source counts when it is the same page in another form (tracking parameters, `&amp;`), as the drafting
  step already allowed.
- The quality check makes up to 3 automatic fix rounds before holding an article (from 2).

## 0.1.2

- **Headlines:** the draft now writes its own headline, which becomes the article's title. Before, every article kept
  the feed item's title, a copy of the source's headline. A headline that is missing, too short or long, or a
  near-copy of the source's is not used: the feed's title is kept, with a note on the idea.
- **Photos of people:** when a story is about a named person, a photo from Wikimedia Commons or Openverse is only
  used if its title or address names that person, and the vision check is shown the file's title. Vision models
  cannot tell people apart, and a word in a name is not a match (a photo of a rose for a person called Rose).
  With no photo of them, the article gets an illustration, never a photo of someone else.
- The alt text of a photo describes what the image check saw in it, not what the search hoped to find.
- Drafts are asked for a body of 1.2 to 2 times draft.min_words, not counting the headline, so that the line edit
  does not leave them just short of the minimum.
- **Quality review:** a reply that cannot be read (cut off, or not JSON) is asked for once more before the check
  counts as not run, and the review's default token limit is 8,000 (from 4,000): reasoning models spent the whole
  budget on hidden reasoning and the reply was cut off.

## 0.1.1

- The Directus guide explains the limits of a self-hosted Directus 12 without a licence: at most 3 people in the app,
  and no custom permission rules (NewsPilot AI's own user needs neither).
- Fixed a newsletter test that failed about one time in sixteen.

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
