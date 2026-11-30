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
5. **Connections, lists and people are not settings.** The CMS and Slack are connected through a
   "Connect" flow; sources, categories and authors are managed on their own pages.
6. **Guardrails are not settings.** Human approval by default, fail-closed checks, the information-gain hold and
   image licensing cannot be switched off from a settings page.

Every setting is defined once in `engine/src/newspilot/settings_registry.py`, with its type, default, label, help
text, `scope` (`site` or `operator`) and `level` (`basic` or `advanced`).

## The admin panel

The open-source admin panel ([`admin.md`](admin.md)) shows a short, chosen set of settings, each with its help
text. Everything else keeps its default and can still be changed with `newspilot setting set`. Search Console,
analytics and Telegram are not part of the engine.

| Panel page | What is on it | Settings |
|---|---|---|
| Dashboard | What needs attention (for example a rejected key), counts of ideas and articles, the worker's last pass | – |
| Story ideas | Shortlisted ideas with Approve, Urgent and Reject (the same as the Slack buttons, for sites without Slack) | – |
| Publishing | Cards: schedule & approval (who approves final articles, articles per day, minimum gap); story filter (minimum score, Slack batch interval); internal links | `tenants.publish_mode`, `publish.daily_limit`, `publish.min_gap_minutes`, `leads.min_score`, `slack.post_every_minutes`, `links.internal`, `links.max_internal` |
| Feeds & outlets | Feeds; outlet rules (allow, block, link only) and press images | – |
| Refresh an article | Paste the address of an article NewsPilot AI published to refresh it; recent refreshes | – |
| Newsletter (admins) | Cards: newsletter (on or off, daily or weekly, day, time, most articles); the next newsletter, with a preview and "Skip this one"; readers (remove, download as CSV); sent newsletters | `newsletter.enabled`, `newsletter.frequency`, `newsletter.day`, `newsletter.time`, `newsletter.max_articles` |
| Categories & authors | Add a category (created in Directus); the default author; each category's author (several may share one) and approval mode | – |
| Site & website | Cards: site (name, language, time zone, publisher, public contact); about (what the site covers, what it is for); look (logo upload, colour scheme, font style); website (footer, IndexNow) | `site.language`, `site.timezone`, `site.audience`, `site.about`, `website.logo`, `website.accent`, `website.font`, `website.footer`, `indexnow.enabled` |
| Connections | Directus (address and token), Slack (channel, tokens, a test message), email for the newsletter (SMTP server, port, security, username, sender address, password, a test email), the website's domain | `directus.url`, `slack.channel`, `smtp.host`, `smtp.port`, `smtp.security`, `smtp.username`, `smtp.from_address` |
| AI & keys | OpenRouter and Exa keys, stored encrypted and never shown again | – |
| Models | The model for each step | `models.*` |
| People | Who can sign in; admins and editors | – |
| Advanced | Cards: quality gate, originality, scouting | `quality.min_score`, `info_gain.min`, `draft.min_words`, `quality.max_copy_run`, `quality.max_quote_words`, `schedule.scout_minutes`, `scout.max_age_hours` |

**First-run wizard.** After the first admin signs in, `/admin/setup` asks for the site's name, language, publisher
and contact; what the site covers and what it is for; the Directus connection; the logo, colour scheme and font; and
the categories. Every step can be skipped, and everything it asks can be changed later on the pages above.

**Not in the panel** (on purpose, to keep it short; defaults apply): house style (`site.house_style`, empty), story
ideas per day (`leads.daily_ideas`, no limit), articles per day per category (`publish.category_daily_limits`, no
limit) and per source outlet (`publish.source_daily_limit`, no limit).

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
| `links.max_internal` | The most links to the site's own articles in one article | `3` |
| `directus.site` | Only for a Directus shared by several sites (a hosting service): this site's short name. Its items are tagged with it, every read is limited to it, and its files go in a folder of its own ([directus.md](directus.md#a-directus-shared-by-several-sites)) | not set |
| `directus.review` | Where editors approve articles: `directus` (publishing a draft there is the approval) or `outside` (approved elsewhere; Directus receives only approved articles) | `directus` |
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
| `ai_image_fallback` | 1 | Automatic: a labelled AI illustration, then the backfill looks for a licensed photo ([`images.md`](images.md)) |
| `body_image_enabled`, `image_backfill_*` (3), `image_upsize_batch` | 5 | Automatic |
| `interlink_enabled` | 1 | `links.internal` (panel) |
| `interlink_max_links`, `interlink_batch`, `interlink_llm_check`, `max_outbound_links`, `index_boost_*` (3) | 7 | `links.max_internal`; the rest automatic. The index boost needed Search Console and is removed. |
| `broken_links_mode` | 1 | Automatic: broken links are reported and fixed |
| `key_facts_enabled` | 1 | Part of the story format in the site profile |
| `story_updates_enabled`, `story_update_days` | 2 | Automatic: follow-ups update the existing story |
| `gsc_property`, `gsc_service_account_json` | 2 | **Removed.** No Search Console in the engine. |
| `gsc_mode`, `gsc_rewrites_per_day`, `gsc_min_impressions`, `gsc_prune_min_site_clicks`, `index_check_*` (2) | 6 | **Removed.** No Search Console or analytics in the engine. New and changed articles are announced with IndexNow instead (`indexnow.enabled`). |
| `refresh_*` (5), `quality_backfill_per_day` | 6 | Later, as one opt-in feature ("refresh older articles"). Off until then. |
| `newsletter_*` (7) | 7 | Later, as a feature with two settings (on or off, and the day). The sender is set in **Connections**. |
| `smtp_host`, `smtp_port`, `smtp_user`, `smtp_password` | 4 | **Connections**: email |
| `telegram_bot_token`, `telegram_channel_id` | 2 | **Removed.** No Telegram in the engine. |
| `icc_rankings_every_days` | 1 | Not in the core. It belongs to a subject-specific plugin, outside this repository. |

**Result:** 75 settings, six model routes and a feed list become about **12 basic site settings** and a few
advanced ones. Connections, sources, categories and authors each get their own page. Everything else is
automatic, or an operator setting.
