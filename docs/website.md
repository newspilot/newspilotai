# The built-in website

A simple, fast news website for each site, served by `newspilot serve`. It shows exactly what the site's Directus
has published, so editors publish in Directus and the article is on the website within about a minute.

## What it has

- **Pages:**
  - the front page;
  - each category (`/city/`);
  - each article (`/city/council-passes-budget`);
  - author pages (`/author/asha-rao`);
  - tag pages (`/tag/budget`);
  - search (`/search?q=...`);
  - your fixed pages from Directus's `legal_page` (`/legal/about`).
  - when the newsletter is on, a sign-up form in the footer and at `/newsletter`, with the confirm and
    unsubscribe pages ([newsletter.md](newsletter.md)).
- **For search engines and feed readers:**
  - structured data (schema.org: `NewsArticle`, `ProfilePage`, `CollectionPage`, breadcrumbs, the publisher and a
    site search box);
  - canonical addresses;
  - Open Graph and Twitter cards;
  - `/sitemap.xml`;
  - `/news-sitemap.xml` (articles from the last two days, as Google News expects);
  - `/feed.xml` (RSS);
  - `/robots.txt`;
  - `/llms.txt` (a plain summary for AI tools).
- **On each article:**
  - the headline, standfirst, byline, date and main image;
  - key points, quick facts and corrections, if the article has them;
  - the text, then tags, then **the author box** at the end.

  If the site chose auto-publish, articles published that way also carry one small line under the byline:
  *"Published after automated checks; not reviewed by an editor."* Articles an editor approved carry no note.
  Sponsored articles and articles with affiliate links say so.
- **Look:** one clean theme with light and dark modes. It is readable at any screen size, and accessible (a skip
  link, visible focus, readable contrast).

## Setting it up

1. **Give the site its address.** Point the domain's DNS at the machine running `newspilot serve`, behind HTTPS
   (on Coolify: add the domain to the service). Then:

   ```bash
   newspilot tenant domain my-site news.example.com
   ```

   A domain can belong to only one site. Requests for an address no site uses get a short "not set up" page.

2. **Connect Directus** if you have not yet ([`directus.md`](directus.md)). The website reads Directus with the
   same `directus.token`.

3. **Make it yours** (all optional):

   ```bash
   newspilot setting set my-site website.logo 4f0c1d2e-0000-0000-0000-000000000000
   ```

   ```bash
   newspilot setting set my-site website.accent "#b3261e"
   ```

   ```bash
   newspilot setting set my-site website.footer "© Example News Ltd, 1 High Street"
   ```

   - The logo is the ID of an image in Directus Files. Without one, the site's name is shown instead.
   - The accent colour is used for links and highlights. Text on it is made black or white, whichever reads better.
   - The front page's description, in search results and feeds, is the site's `site.audience` setting.

To try it on your own computer, without a domain, tell the web process which site to show:

```bash
NEWSPILOT_SITE=my-site newspilot serve --port 8000
```

## What stays private

- Only items that are **published**, with a publication time that has passed, are shown. Drafts, archived items and
  scheduled articles never reach readers, even at their address.
- Images are served through the website (`/media/...`), resized and cached. Readers never see the Directus address,
  and a file is served only if published content uses it: the logo, a published article's image or an image inside
  its text, or an author's photo. Only images are served, and never SVG files, which can carry scripts.
- Article text is cleaned before it is shown:
  - scripts, styles, forms and event handlers are removed;
  - links must be ordinary web or email links;
  - embeds are allowed only from YouTube and Vimeo.
- Pages send a strict Content Security Policy (no scripts at all), `nosniff` and a referrer policy.

## Caching

Directus is asked at most once a minute for each list or article (every five minutes for the full list behind the
sitemaps and tag pages). Pages and feeds tell browsers and CDNs they may keep them for a minute. Images may be kept
for a day.
