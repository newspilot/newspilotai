# Settings: few, clear, with safe defaults

A site owner should be able to read every setting on one page and understand it. The bots NewsPilot AI grew out of
had 75 settings, six model routes and a feed list on one admin page. Most of them were tuning knobs, or connections
dressed up as settings. This page sets out where each kind of setting lives in NewsPilot AI.

## Rules for adding a setting

1. **Prefer automatic.** If the engine can decide well on its own, it decides and there is no setting.
2. **The default must be safe and sensible**, so a site works without anyone touching the setting.
3. **Site settings stay within a budget.** There are at most 12 basic site settings. A test enforces this
   (`test_site_settings_stay_few`). Raising the budget is a deliberate decision, recorded here.
4. **Tuning knobs are operator settings**, not site settings. On a self-hosted install the operator is the
   site owner, so they can still change them. On the hosted service the operator is NewsPilot AI, and customers
   do not see them.
5. **Connections, lists and people are not settings.** CMS, Slack and Search Console are connected through a
   "Connect" flow; sources, categories and authors are managed on their own pages.
6. **Guardrails are not settings.** Human approval by default, fail-closed checks, the information-gain hold and
   image licensing cannot be switched off from a settings page.

Every setting is defined once in `engine/src/newspilot/settings_registry.py`, with its type, default, label, help
text, `scope` (`site` or `operator`) and `level` (`basic` or `advanced`).

## What site owners see

**Site settings page.** About twelve basic settings, plus a few advanced ones behind a "More options" link.

| Group | Setting | Default | Status |
|---|---|---|---|
| Site | Name, address (URL) | set during setup | **built** (the tenant's name, and `newspilot tenant domain`) |
| Website | Logo (an image in Directus) | the site's name | **built** (`website.logo`) |
| Website | Accent colour | `#1a56db` | **built** (`website.accent`) |
| Website (advanced) | Footer text | © the publisher | **built** (`website.footer`) |
| Site | Language (a code such as `en`, `hi`, `pt-BR`) | `en` | **built** (`site.language`) |
| Site | What the site covers, and for whom (one or two sentences; story ideas are scored against it) | empty | **built** (`site.audience`) |
| Site | House style, in the owner's own words (optional; added to the writer's instructions) | empty | **built** (`site.house_style`) |
| Site | Time zone | chosen during setup | planned |
| Site | Publisher name and public contact (shown in the AI disclosure) | set during setup | stored on the tenant; page planned |
| Publishing | Who approves the final text: a person, or auto-publish | a person | **built** (`tenants.publish_mode`) |
| Publishing | New articles per day | no limit | **built** (`publish.daily_limit`) |
| Publishing (advanced) | Minutes between new articles | no gap | **built** (`publish.min_gap_minutes`) |
| Publishing (advanced) | New articles per day from one source outlet | no limit | **built** (`publish.source_daily_limit`) |
| Story ideas | Story ideas per day sent for approval | no limit | **built** (`leads.daily_ideas`) |
| Images | When no licensed photo is found: a labelled AI illustration, no image, or hold for an editor | labelled AI illustration | planned |
| Links | Add links to the site's own related articles | on | planned |

**Other pages** (lists and people, not settings):

| Page | What is on it |
|---|---|
| Connections | Where to publish (open source: Directus, which the built-in website shows; the hosted service adds WordPress, Ghost and Webflow), Slack, Google Search Console, and later email and social channels. Each uses a "Connect" flow that checks the connection. Directus is **built**: the setting `directus.url` and the secret `directus.token` (see [`directus.md`](directus.md)). Slack is **built**: the secrets `slack.bot_token` and `slack.signing_secret`, and the setting `slack.channel` (see [`slack.md`](slack.md)). |
| Sources | Feeds and sites to watch, and outlets to avoid. |
| Categories and authors | The site's real categories (synced from its CMS). Each one has its approval mode (person or auto), an optional daily limit (`publish.category_daily_limits`) and the author who writes it. |
| Team | Who can approve stories and articles. |

## Operator settings

These are for whoever runs the installation. On a self-hosted install that is the site owner, and the settings
page shows them under "More options" with an "operator" tag. On the hosted service they are not shown:
NewsPilot AI chooses the models and tests them against each other.

| Setting | What it is | Default |
|---|---|---|
| `schedule.scout_minutes` | How often the worker reads the site's sources | `180` |
| `scout.max_age_hours` | Feed items older than this are skipped as no longer news | `72` |
| `quality.min_score` | The lowest quality score (0 to 100) that passes; below it, or with a must-fix problem, the article is held | `60` |
| `info_gain.min` | The lowest information gain (0 to 5) that passes; below it the article is held as adding too little | `2` |
| `quality.max_copy_run` | A paragraph repeating this many words in a row from one source counts as copying | `25` |
| `quality.max_quote_words` | The longest quotation allowed, in words | `30` |
| `draft.min_words` | A shorter draft gets one more attempt with more context; if still short, it is held for an editor | `400` |
| `leads.min_score` | Story ideas scoring below this (0 to 10) are skipped rather than sent to editors | `6` |
| `models.score` | Model that rates new story ideas and suggests a category (in batches) | `deepseek/deepseek-v4.1-flash-1017` |
| `models.draft` | Model that writes the article from the research pack | `openai/gpt-6-luna-pro` |
| `models.rewrite` | Model that edits the draft into the house style | `anthropic/claude-haiku-5.5` |
| `models.review` | Model that checks the article against its sources (use a different family from drafting) | `anthropic/claude-haiku-5.5` |
| `models.seo` | Model for the headline, description and tags, and for scoring story ideas | `deepseek/deepseek-v4.1-flash-1017` |
| `models.image_brief` | Model that picks search terms for a licensed photo, and a scene for an illustration | `deepseek/deepseek-v4.1-flash-1017` |
| `models.image_check` | Model that checks whether a candidate image fits the story | `google/gemini-2.5-flash-lite` |
| `models.image` | Model that draws a labelled illustration when no licensed photo is found | `black-forest-labs/flux.2-klein-4b` |

Each value is either a model ID (`vendor/model`) or JSON with `model`, `temperature` (0 to 2) and `max_tokens`.
The defaults are the models the maintainers' own sites ran in production in November 2026. Another installation
can replace this whole mechanism with its own model router (`NEWSPILOT_MODEL_ROUTER`); see
[architecture.md](architecture.md#ai-models).

## What happened to each of the old bot settings

| Old settings | Count | Where they go |
|---|---|---|
| `site_name`, `site_url` | 2 | Site settings (basic) |
| `directus_url`, `directus_token`, `directus_*_collection` | 5 | **Connections**: connect the CMS once. Collection names are fixed by the global layout (`newspilot directus setup`), so there is nothing to choose |
| `slack_bot_token`, `slack_signing_secret`, `slack_channel_id` | 3 | **Connections**: "Add to Slack", then pick a channel. Self-hosted: the operator's own Slack app credentials. |
| `openrouter_api_key`, `exa_api_key`, `brightdata_api_key`, `brightdata_serp_zone`, `tinyfish_api_key` | 5 | **Operator secrets** (self-hosted). Hosted service: managed for you, or bring your own key. |
| Model routes (6 stages) | 6 | **Operator settings.** Self-hosted: you choose. Hosted service: chosen and tested by NewsPilot AI. |
| Feeds list | – | **Sources** page |
| `article_author_id`, `article_author_map` | 2 | **Categories and authors** page |
| `publish_interval_minutes` | 1 | Replaced by the optional publishing limits (minimum gap, daily limit) |
| `scout_interval_minutes` | 1 | Automatic (operator setting) |
| `lead_scoring_enabled`, `lead_min_score`, `lead_max_per_run`, `lead_max_age_hours`, `lead_index_focus` | 5 | One basic setting, **story ideas per day**. Scoring and freshness are automatic. |
| `info_gain_mode`, `info_gain_min` | 2 | **Guardrail, always on.** The threshold is an operator setting. |
| `quality_mode`, `quality_min_score`, `quality_max_rounds` | 3 | **Guardrail, always on.** Thresholds are operator settings. |
| `ai_image_fallback` | 1 | One basic setting: **when no licensed photo is found** |
| `body_image_enabled`, `image_backfill_*` (3), `image_upsize_batch` | 5 | Automatic |
| `interlink_enabled` | 1 | One basic setting: **add internal links** |
| `interlink_max_links`, `interlink_batch`, `interlink_llm_check`, `max_outbound_links`, `index_boost_*` (3) | 7 | Automatic (operator settings) |
| `broken_links_mode` | 1 | Automatic: broken links are reported and fixed |
| `key_facts_enabled` | 1 | Part of the story format in the site profile |
| `story_updates_enabled`, `story_update_days` | 2 | Automatic: follow-ups update the existing story |
| `gsc_property`, `gsc_service_account_json` | 2 | **Connections**: Google Search Console |
| `gsc_mode`, `gsc_rewrites_per_day`, `gsc_min_impressions`, `gsc_prune_min_site_clicks`, `index_check_*` (2) | 6 | Automatic reports. Title rewrites and pruning come later, as an opt-in feature with a single switch. |
| `refresh_*` (5), `quality_backfill_per_day` | 6 | Later, as one opt-in feature ("refresh older articles"). Off until then. |
| `newsletter_*` (7) | 7 | Later, as a feature with two settings (on or off, and the day). The sender is set in **Connections**. |
| `smtp_host`, `smtp_port`, `smtp_user`, `smtp_password` | 4 | **Connections**: email |
| `telegram_bot_token`, `telegram_channel_id` | 2 | **Connections**: social channels (later) |
| `icc_rankings_every_days` | 1 | Not in the core. It belongs to a subject-specific plugin, outside this repository. |

**Result:** 75 settings, six model routes and a feed list become about **12 basic site settings** and a few
advanced ones. Connections, sources, categories and authors each get their own page. Everything else is
automatic, or an operator setting.
