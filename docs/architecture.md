# Architecture

NewsPilot AI is one engine that runs a single site (self-hosted) or many sites (hosted service) from the same
code. The self-hosted edition is simply the multi-tenant engine with one tenant. That way the two editions
cannot drift apart.

## Building blocks

| Part | Choice | Why |
|---|---|---|
| Storage | One PostgreSQL database. Every tenant-owned row has a `tenant_id`, with row-level security as a backstop. | Tenancy built in from day one avoids the most expensive rewrite later. |
| Schema | Owned by the engine, migrated with Alembic | The engine, not a CMS, is the system of record. A CMS is a place to publish to. |
| Settings | `tenant_settings` (JSONB) in Postgres | Durable and per tenant |
| Secrets | `tenant_secrets`, envelope-encrypted: a per-tenant data key wrapped by a master key | A database dump alone never exposes customer keys. |
| Jobs | A Postgres-backed queue (Procrastinate first). Each article is a workflow keyed by `(tenant_id, source_item_hash)`. | Idempotent and retriable, with no extra infrastructure for self-hosters |
| Cache | Redis, optional, for caches only | Nothing in Redis is a source of truth. |
| LLM and search | OpenRouter, plus search providers. Usage and cost are recorded per article; the engine sets no spending cap. | A measured cost per article, without blocking work |
| Publishing limits | Optional site settings (per day, per category, per source outlet, minimum gap), off by default | The owner decides the pace, with help text on Google's scaled-content policy |
| Publishing | Adapters behind one interface: `create_or_update`, `delete`, `health_check` | Open source: a built-in simple website and Directus. The hosted service adds other CMS connectors, an articles API and webhooks. |
| Approval | A state machine in the engine. The admin panel is the main review surface; Slack and email notify. | Approval cannot depend on one chat tool. |

## Tenancy and row-level security

- Tables are owned by a migration role. The application connects as a separate **non-owner** role, and every
  tenant table has `ENABLE` and `FORCE ROW LEVEL SECURITY`, so even the owner is filtered.
- The current tenant is set per **transaction** with `set_config('newspilot.tenant_id', …, true)`. A pooled
  connection cannot carry one tenant's setting into another tenant's request.
- Policies read the setting with `NULLIF(current_setting('newspilot.tenant_id', true), '')`. With no tenant set,
  queries see no rows; they never see every row.
- Application code goes through `TenantContext`. Tests seed two tenants and assert that neither can read or
  write the other's rows, and that every table with a `tenant_id` column has a forced policy.

## The worker

`newspilot worker run` is the one long-running process. It runs every site's pipeline, pass after pass (by default
once a minute), using only the database: no separate queue or broker to set up.

- **One worker per site at a time.** A site is claimed with a lease in `tenant_schedule`. A lease left by a crashed
  worker runs out after 30 minutes, so you can run several workers safely.
- **On each pass:**
  - scout if `schedule.scout_minutes` have passed;
  - score new ideas, right after a scout and otherwise at most every 15 minutes;
  - post shortlisted ideas to the site's Slack channel, and remove messages for ideas decided elsewhere;
  - research approved ideas, urgent ones first;
  - draft those whose research is ready;
  - quality-check new drafts, and articles in review whose text changed since their last check (follow-up
    updates).
- **Retries match the earlier bots:**
  - "waiting for more coverage" is tried again after 4 hours;
  - errors are tried again after 1 hour;
  - research and drafting share 3 tries per idea, after which it expires with a note;
  - a review that could not run is retried hourly, and the gate holds the article after three tries;
  - being out of credits on the hosted service pauses drafting and never counts as a try.
- **Isolation between steps:** each step is wrapped, so one failing step or site never stops the others. Steps
  make their network calls outside database transactions.

## AI models

Every model call goes through one client (`newspilot.llm.client.LLMClient`):

- **Routing:** the active `ModelRouter` picks the model for each pipeline step (`draft`, `rewrite`, `review`,
  `seo`, `image_check`, `image`). The default router reads the `models.<step>` operator settings, falling back to
  each step's default. Another installation can plug in its own router by setting
  `NEWSPILOT_MODEL_ROUTER=package.module:attribute`, for example to choose models centrally and run A/B tests. The
  core never depends on that code.
- **Keys:** the site's own key (secret `openrouter.api_key`, bring-your-own-key) is used if present, else the
  installation's (`NEWSPILOT_OPENROUTER_API_KEY`). A site key the provider rejects is marked invalid, and the engine
  never switches to the installation's key in its place.
- **Retries:** network errors, 429 and 5xx responses are retried up to three times with backoff. An empty reply is
  retried once, with a larger token budget if the model hit its limit.
- **Usage records:** every attempt is written to `usage_records` in its own transaction, with tokens, cost,
  latency, model, variant and whose key paid. Records are append-only and are never used to block anything.
- **Signals for comparing variants:** `llm.usage.for_article()` gives cost per article, including work on its lead.
  `signals.edit_share()` measures how much of the AI's text an editor changed before approving it.
  `signals.report()` combines them with the outcome.

## Pipeline

```
scout → score → research → draft → humanize → quality gate → information-gain hold → review → publish
```

Every step records what it did, what it cost and why. Any step that cannot decide holds the article for an
editor; it never publishes it.

- **Scouting** (`newspilot.scout`): each enabled source (a feed) is fetched with `newspilot.fetch`, and fresh
  items become leads, once each. The fetcher:
  - only connects to **public addresses**, including every redirect target, so a feed address cannot point the
    server at internal systems;
  - **respects robots.txt** (RFC 9309) and identifies itself as `NewsPilotAI`;
  - honours conditional requests, a size cap and a timeout.

  Items older than `scout.max_age_hours` are skipped, and undated items are judged by any full date in their
  address. **Outlet rules** decide per domain: `block` (never used), `link_only` (can be a lead and be cited, but
  its text is never fetched or used) or `allow`. A feed that sends `tdm-reservation: 1` makes its own items
  link-only. No language is assumed.
- **Scoring** (`newspilot.scoring`): new leads are scored in batches by the `score` model. It sees the site's own
  description (`site.audience`), its language, its categories with their descriptions, and what the site covered
  in the last three days. The score (0 to 10) adds up reader interest (0-3), real news (0-3) and reader demand
  (0-4), minus 3 if the event was already covered. The model also flags items that report the same event, and
  suggests a category, so this works in any language.
  - Leads at or above `leads.min_score` are shortlisted for an editor, best first, up to `leads.daily_ideas` if the
    site sets one.
  - The rest are skipped with a reason, and an editor can still approve them.
  - Stale leads expire.
  - If the model cannot answer, leads stay `new` for the next run. Nothing reaches an editor unscored.
  - Feed text is fenced in the prompt and treated as data, and replies are parsed strictly.
- **Research** (`newspilot.research`): runs for leads an editor has approved.
  - **The original report** is read directly, through the safe fetcher. The search provider's crawler is used only
    after a *technical* failure, never to get round robots.txt or a 401, 403, 429 or 451 answer.
  - **Related coverage** comes from the search provider (Exa first; the adapter is pluggable, and its key follows
    the same site-key-first rule as AI models).
  - **Outlet rules apply:** `block` is dropped, `link_only` and TDM opt-outs are kept as citations with no text
    stored (enforced by the database), and `allow` outlets are treated as official.
  - **Sources count once per outlet**, and the original's outlet never counts as independent.
  - **Enough to write from** means a readable original of 300+ words plus one independent report of 150+ words, or
    two independent reports of 150+ words. Otherwise the lead **waits** for more coverage.
- **Drafting** (`newspilot.drafting`): an approved lead with ready research becomes an article.
  - **The draft** is written by the `draft` model from the research pack only, with source texts fenced as data.
    The prompt comes from the site profile (name, language, audience, optional `site.house_style`) and the
    category. If the draft is under `draft.min_words`, there is one more attempt asking for more context from the
    sources, never padding.
  - **The line edit** by the `rewrite` model keeps every fact, quote and link. If it cuts more than 60% of the
    words, the draft is kept instead.
  - **All model output is cleaned** (`html_clean`): only article tags, no attributes except a link's address.
    Links survive only if they point at a research source, one per outlet and five in all.
  - **Storage:** the article is stored as `draft` and `humanize` revisions, so the machine's text can be compared
    with any human edit. A draft that is still too short is held.
  - **One article per lead**, enforced by a unique index. Regenerating adds a revision and resets approval.
  - **Credit hooks:** `hooks.DraftHooks` (`NEWSPILOT_DRAFT_HOOKS`) let a hosted service reserve a credit before
    the job, or pause drafting, and charge or release it afterwards. Self-hosted installs register none.
- **Quality gate** (`newspilot.quality`, `newspilot.gate`):
  - **Code checks:** length; numbers not found in any source; copying (a run of `quality.max_copy_run` words in
    one paragraph, or over 15% of the article, from one source, quotes excepted); quotations over
    `quality.max_quote_words`; no source linked; repeated sentences; empty headings and one-item lists.
  - **One AI review** (`review` step): claim verdicts, scores, issues and **information gain** (0 to 5), plus the
    share of sentences that restate the original.
  - **Fixing:** must-fix problems in specific paragraphs are rewritten by the writing model, and each edit is
    validated (no new numbers, same kind of paragraph, links only to sources). This happens at most twice, each
    time as a `quality_fix` revision, and is checked again.
  - **Passing** needs no must-fix problem, no unsupported or contradicted claim, a score of at least
    `quality.min_score`, information gain of at least `info_gain.min` (and no heavy restating), and a credited
    source. A passing article goes to review, or is auto-approved in auto mode with exactly these results. Anything
    else is **held** with the reasons.
  - **Fails closed:** if the review cannot run, the article stays put and is retried, and after three tries it is
    held. Every result is stored, append-only, in `article_checks` against the revision's content hash.
  - **Images:** an article with no image counts as passing the image check, because it has nothing unlicensed. Image
    backfill adds a licensed image later.
- **Quality gate:** a fact check against the source pack by a different model family from the writer, plus
  deterministic checks (length, banned phrases, attribution).
- **Originality:** an information-gain hold, similarity limits against each source, and a cap on quote length.
- **Pace (optional):** publishing limits from the site's settings. Over a limit, an approved article waits; it is
  not held. A person may override, and the override is recorded. Corrections to live articles are never delayed.
- **Images:** licensed sources only, with provenance stored (source, licence, licence URL, author, page, time of
  check). AI illustrations are labelled in their metadata and never show real people or events
  photorealistically.
- **Review:** an editor approves the final text with a checklist. Any regeneration resets the approval. The
  approver is stored with the article.

## Follow-up stories

A new report can be about a story the site already published: a result after a preview, a verdict after a trial.
Rather than a second article, the engine updates the first one (`newspilot.followups`).

- **Spotting one:** the scoring prompt also lists the articles the site first published in the last 14
  days, labelled A1, A2 and so on. The model may answer `update_of` with one label. That lead is not penalised as
  already covered; it is shortlisted with "an update to: <title>" in its reason, and stored in `leads.follow_up_of`.
  An editor still approves it as usual.
- **Writing it:** after research, the article's current text and the new research go to the `draft` model, which
  rewrites the article with an "Update:" paragraph first and keeps the facts that still stand. The `rewrite` line
  edit and the same cleaning follow; links may point at the old sources, the new ones or the site's own pages.
  The result is an `update` revision of the same article, and approval is reset.
- **Checking it:** the quality gate checks the new revision against the old and new research together. Nothing
  can publish it before that check passes.
- **Publishing it:** in human mode the update is saved as a Directus content version, so the live article does not
  change until an editor promotes the version, which is their approval. In auto mode it goes live straight away,
  with `content_updated` set and the not-reviewed label.
- **When the target is gone:** if the article was unpublished, archived or held meanwhile, the lead is drafted as
  a new article instead.

## Refreshing an article

An editor can ask for an older article to be refreshed: on the admin panel's **Refresh an article** page, they paste
its address (`newspilot.refresh`). Nothing is refreshed on a schedule.

- **Which articles:** only articles NewsPilot AI wrote and published on this site, found by their address on the
  site's domain (or by path). An article written by hand in Directus, one that is not live, or one with a change
  already waiting is refused with the reason. One refresh per article at a time.
- **The request** is a story idea of kind `refresh`, approved by the person who asked.
- **Research:** recent coverage of the article's subject, from its first publication (at least 14 and at most 90
  days back). The site's own pages, blocked outlets and sources the article already used are left out; outlet rules
  apply as for any story. With no readable new report, the refresh ends as "nothing new" and the article is left as
  it is.
- **Writing:** a real development goes first, in an "Update:" paragraph, and what is out of date is corrected.
  Otherwise the article gains the context the new reporting gives, and unclear sentences and headings are made
  clearer. Only what the article or the new sources support. If the model finds nothing worth changing, it says
  "NO CHANGE" and the article is left as it is.
- **Checks and approval** are those of a follow-up: an `update` revision, the quality gate against the old and new
  sources, and in human mode a Directus content version that an editor promotes. A refresh never becomes a new
  article.

## The newsletter

An optional daily or weekly email of newly published articles (`newspilot.newsletter`;
[newsletter.md](newsletter.md) has the setup). Readers sign up on the website and confirm by email (double opt-in);
every email has a one-click unsubscribe (RFC 8058). The worker sends it through the site's own SMTP server, at the
chosen time in the site's time zone. It lists only what the website shows, from Directus, with the same "not
reviewed" label. Each period is sent once, and an interrupted send carries on without duplicates. Admins can
preview and skip the next one in the panel.

## Slack approvals

Editors approve story ideas in Slack ([`slack.md`](slack.md) has the setup). The worker posts each shortlisted
idea with the site's categories in a menu and **Approve**, **Urgent** and **Reject** buttons, and records where it
posted it in `lead_notices`, so an idea is posted only once. Clicks arrive at `newspilot serve`, a small web process
(Starlette), at `/slack/<site>/interactions`:

1. The request must carry a valid signature for the site's own signing secret and be under five minutes old. A site
   without a signing secret accepts no clicks.
2. The click must come from the site's channel. The person is recorded as `user:slack:<workspace>:<user>`, so
   `leads.approve()` and `leads.reject()` accept it as a person, and the decision is written to the audit log.
3. The database work happens before Slack gets its answer; the private confirmation and the deletion of the
   message are sent just after, so Slack's three-second limit is never an issue.

A token that Slack rejects is marked invalid and not used again until it is replaced, as with AI keys.

## Publishing (Directus)

Every open-source site publishes through Directus ([`directus.md`](directus.md) has the setup). The layout is one
global set of collections (`newspilot.directus_schema`): Articles, Categories, author and legal_page.
`newspilot directus setup` only adds what is missing.

- **Sending:** the worker's `publish` step saves an article that passed its checks:
  - in "human" mode, as a Directus draft;
  - in "auto" mode, as published. `workflow.mark_published()` runs first, in the same transaction, so a
    publishing limit or a refusal means nothing goes out.

  `article_publications` links each article to its item.
- **Approval by publishing:** when an editor publishes a draft, the engine records it as that person's approval
  (`user:directus:<user>`). Their ticked `review_checklist` becomes the approval checklist, and any text they
  changed becomes a `human_edit` revision first. It refuses, and puts the item back to draft, in two cases:
  - the checklist is incomplete;
  - the change came from NewsPilot AI's own Directus user.
- **Later changes:** corrections to a live article become revisions approved by their editor. Unpublishing,
  archiving and deleting are recorded.
- **Bylines:** categories and authors are mirrored from Directus (`authors`, `categories.author_id`). A category's
  author is used, else the site's default; several categories can share one author. A demo author is seeded at
  setup. Publishing under it is allowed, with a warning on each article.
- **Safety:** Directus addresses must be public `https://` addresses unless the operator sets
  `NEWSPILOT_ALLOW_PRIVATE_CMS=1`.
- **Shared Directus:** with the operator setting `directus.site`, several sites share one Directus. A scoped
  client (`directus.SiteClient`) tags what a site writes and limits what it reads and changes to its own items; with
  `directus.review = outside`, approval happens outside Directus and only approved articles are sent
  ([directus.md](directus.md#a-directus-shared-by-several-sites)).

## Images

`newspilot.images` and `newspilot.image_search` ([`images.md`](images.md)) give each checked article a main image
before it goes to Directus.

- **Candidates, in order:**
  - reference pages that declare an open licence, or that come from outlets the owner marked as press
    (`outlet_rules.press_images`);
  - Wikimedia Commons;
  - Openverse.

  Only CC0, public domain, CC BY and CC BY-SA, at least 800 pixels wide, read from the file itself.
- **Vision check:** a vision model checks each candidate. It fails open, as chosen, and the result is recorded.
- **Fallback:** an AI illustration (flat style, no people, text or logos), labelled inside the file with IPTC
  `trainedAlgorithmicMedia` and in its credit.
- **Records:** `article_images` stores the provenance of each image (rows are replaced, never rewritten).
  `article_image_state` drives the backfill: 1, 3, 12, 24 and 48 hours, for up to 14 days. An editor's own image in
  Directus is never replaced.
- **Never blocking:** an article is sent once its first search has run, or after 30 minutes. A failing image step
  never stops publishing.

## The admin panel

`newspilot.admin` adds `/admin` to `newspilot serve`, on each site's own address ([`admin.md`](admin.md)).

- **Accounts:** `panel_users` and `panel_sessions`, scoped to the site by row-level security. Passwords are scrypt
  hashes, and only a hash of each session token is stored.
- **Requests:** every change is checked for the session's CSRF token and the same origin.
- **Who did it:** changes are made as `user:panel:<id>`, a person, so they pass the same rules as the command line
  (for example, only a person may change publishing modes or approve a story idea) and are audited under their
  name.
- **Settings:** the settings page shows only settings with `panel=True`, in the sections the site owner chose
  (`admin.app.SECTIONS`). A test checks that every one has a place, and that hidden ones never appear.

## Internal links and IndexNow

`newspilot.linking`:
- **Forward links:** links a new draft to the site's live articles whose headline it mentions, as an
  `internal_links` revision before the quality check. The gate's fixer keeps such links.
- **Backlinks:** after publishing, up to three older live articles get a link to the new one. That is the one change
  the engine may make to a live article without a new review, under these rules:
  - `workflow.add_link_revision()` refuses any change but added links to the site's own articles;
  - a `links_added` decision carries the previous approval forward, so the reader label stays the same;
  - the database checks again that title, standfirst and words are identical apart from link tags
    (`newspilot_text_without_links`);
  - Directus is updated in the same transaction.

`newspilot.indexnow` sends the addresses of articles published, changed or taken down to IndexNow. The website
serves the key at `/<key>.txt`.

## The built-in website

`newspilot.website` adds the website's routes to `newspilot serve` ([`website.md`](website.md)).

- **Which site:** each request is matched to its site by host name. `tenants.domain` is unique, and the lookup is
  `newspilot_tenant_for_domain()`, a SECURITY DEFINER function that answers only for active sites.
- **Content:** read from the site's Directus. Every article query asks for status "published" and a publication time
  that has passed. Results are cached for a minute.
- **Safety:**
  - article and page HTML is cleaned on the way out (`website.sanitize`), with a tag and attribute allowlist,
    safe links and embeds from known video players only;
  - Directus images are rewritten to `/media/<id>`, which serves a file only if published content uses it, and
    only raster images;
  - pages send a Content Security Policy that allows no scripts.
- **Search-engine markup:** `website.seo` builds the structured data, sitemaps, RSS, robots.txt and llms.txt.
- **Disclosure:** only articles published without a person's review (`ai_disclosure = not_human_reviewed`) carry a
  small label. Articles an editor approved show the author box at the end, and no note.

## Approval workflow

```
draft ──submit──▶ in_review ──approve / auto_approve──▶ approved ──publish──▶ published ──unpublish──▶ unpublished
  │                   │  ▲                                  │                    │
  └──hold──▶ held ────┘  └────────── any new revision resets the approval ───────┘
```

- Every change to an article's text is a new **revision**. Revisions are immutable, and each one's
  `content_hash` is computed by the database from its text.
- An **approval** is a decision on one exact revision. It records who decided, when, the content hash and a
  checklist. Approvals are immutable, and the latest decision on a revision is the one that counts.
- A **new revision cancels the approval.** A live article that is edited stays live with its approved text
  until the new revision is approved.
- An editor can **unpublish** at any time.

### Publishing modes

Who signs off the final text is set per site, and each of the client's own categories can override it:

| Mode | Final text approved by | Requirements | Readers are told |
|---|---|---|---|
| `human` (**default** for every new site) | a person, with a checklist (facts, quotes, images, sources) | none | `human_reviewed` |
| `auto` (opt-in) | the system | a person approved the **lead** (for example with a Slack button), and **every automated check passed** (quality gate, information gain, image licences, source credits) | `not_human_reviewed` |

- A category can be `human`, `auto`, or follow the site. A routine category can auto-publish while others still
  need an editor.
- In `auto` mode, anything missing or failed **holds** the article for a person, with the reason. It never
  publishes on a guess.
- Only a person can switch a site or a category to `auto`, and every change is in the audit log.
- Switching back to `human` stops any auto-approved article that has not yet been published.
- Auto-published articles carry the `not_human_reviewed` disclosure. Under the EU AI Act (Article 50), AI text
  published to inform the public must be labelled unless a person reviewed it, and approving the lead is not a
  review of the final text.

### What the database enforces

These rules hold even if application code is wrong or bypassed:

| Rule | Enforced by |
|---|---|
| `approved` decisions come only from people (`user:` or `cli:`) | `CHECK` on `approvals` |
| `auto_approved` decisions come only from the system and record that every check passed | `CHECK` on `approvals` |
| An auto approval needs `auto` mode and a lead approved by a person | trigger on `approvals` |
| An approval matches its revision's exact text | trigger on `approvals` |
| Publishing needs a valid approval of exactly that revision, and a true label (`human_reviewed` only with a person's approval); this is checked again whenever a live article's label changes | trigger on `articles` |
| "Approved" always refers to the current revision | `CHECK` on `articles` |
| Only a person switches a site or category to `auto`, or approves a lead | `CHECK`s on `tenants`, `categories`, `leads` |
| An article points only at its own revisions and categories, in its own tenant | composite foreign keys |
| Revisions and approvals are never changed or deleted | grants, plus triggers that also stop the owner |

## Subject-neutral core, configurable sites

The core never contains anything specific to one subject, site or market. All of that is configuration:

- **Site profile (data):** sections and their rules, story formats and lengths, house style, prompts, entity
  lists and feeds. It is stored per tenant and can be exported and imported as a file.
- **Plugins (code, optional):** structured data sources and story templates for a particular subject. Plugins
  live outside the core repository and talk to the engine through a small, versioned interface.

CI runs `scripts/check_neutral.py` to catch subject-specific terms in the core.

## Layout

```
engine/          Python package `newspilot`: domain, pipeline, gates, adapters, storage
  src/newspilot/
  tests/
docs/            design notes (database.md: roles, environment, first run)
deploy/dev/      Docker Compose for a local development database
scripts/         repository checks
```

The worker (`newspilot worker run`) and the web process (`newspilot serve`) are part of the engine package. The
simple admin panel and the simple website will be served by the web process when they are built.

## Open source and the hosted service

NewsPilot AI is one engine with two editions. This repository is the open-source edition, and it is complete for
running your own site: every step of the pipeline and every quality gate is here.

| | Open source (this repository, AGPL-3.0) | Hosted service (separate, not in this repository) |
|---|---|---|
| Pipeline and quality gates | All of it | The same engine |
| Admin | A simple admin panel | A fuller admin, with plans, billing and team features |
| Publishing | A built-in simple website, and a Directus connector | Also WordPress, Ghost and Webflow connectors, a WordPress plugin, themes and custom domains |
| For developers | The database and the command line | An articles API with SDKs, and webhooks |
| Models | You choose them | Chosen and tested by NewsPilot AI |
