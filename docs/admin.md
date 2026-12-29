# The admin panel

A simple admin panel for each site, at **/admin on the site's own address** (served by `newspilot serve`, like the
website). It is plain HTML forms, with no scripts, so it works in any browser and on a phone.

## Who can sign in

Each person has their own account (email and password) for one site. Every change they make is recorded in the
audit log under their name.

| Role | Can |
|---|---|
| **Editor** | See the status, decide story ideas, refresh articles, manage sources and outlets, choose the author of each category |
| **Admin** | All of that, plus settings, publishing modes, connections, the newsletter, AI keys and models, and people |

`newspilot quickstart` creates the first admin. To add one from the command line yourself (the password is asked for
and never typed on the command line):

```bash
newspilot user add my-site you@example.com "Your Name" --role admin
```

After that, admins add people in the panel (People). Other commands: `newspilot user list`, `newspilot user password`
(a forgotten password), `newspilot user disable` and `newspilot user enable`.

To open the panel on your own computer without a domain:

```bash
NEWSPILOT_SITE=my-site newspilot serve
```

Then go to `http://127.0.0.1:8000/admin`.

## First-run setup

After the first admin signs in, the panel opens a short setup wizard (`/admin/setup`):

1. **Your site:** name, language, publisher and public contact.
2. **About:** what the site covers (story ideas are scored against it) and what it is for (shown on the website's
   About page and to search engines).
3. **Connect Directus:** its address and NewsPilot AI's token.
4. **Look:** logo upload (PNG, JPEG or WebP, kept in Directus Files), a colour scheme (six presets or your own
   colour) and a font style (classic, modern or mixed).
5. **Categories:** one per line, with what belongs in each. They are created in Directus.

Every step can be skipped, and "Finish later" leaves the wizard. Everything it asks is saved like any other setting,
and can be changed at any time on **Site & website**, **Connections** and **Categories & authors**.

## Pages

The panel looks like the earlier bot admin: a sidebar with grouped sections, and cards that each save on their own.

| Section | Page | What is on it |
|---|---|---|
| | Dashboard | What needs attention (a rejected key, no Directus, no domain, the demo author still in use), counts, and the worker's last pass |
| | Story ideas | Ideas waiting for an editor, with Approve, Urgent and Reject: the same as the Slack buttons, so a site works without Slack too |
| Content | Publishing | Schedule & approval; story filter; internal links |
| Content | Feeds & outlets | Feeds to read; outlet rules (allow, block, link only) and press images |
| Content | Refresh an article | Paste the address of an article NewsPilot AI published to have it made current and better from fresh reporting; recent refreshes and where each one is (see [architecture](architecture.md#refreshing-an-article)) |
| Content | Newsletter (admins) | Turn the newsletter on, daily or weekly, day and time; preview the next one and skip it; readers (remove, download as CSV); sent newsletters ([newsletter.md](newsletter.md)) |
| Content | Categories & authors | Add a category; the default author; each category's author (several categories can share one) and, for admins, who approves its final articles |
| Setup | Site & website | Site (name, language, publisher, contact); about; look (logo, colours, font); website (footer, IndexNow) |
| Setup | Connections | Directus, Slack (with a "send a test message" button) and the website's domain |
| Setup | AI & keys | The site's OpenRouter and Exa keys |
| Setup | API (admins) | Keys for the read-only articles API: make one (shown once), see when each was last used, revoke ([api.md](api.md)) |
| Setup | Models | The model for each step |
| Setup | People | Who can sign in, their roles; add people, turn accounts off |
| Setup | Advanced | Quality gate, originality limits, scouting |

You can also change your own password (click your name).

Keys and tokens are stored encrypted. After saving, the panel only shows that a key is saved, its status and its
last four characters, never the key itself.

## Security

- **Passwords:** stored only as scrypt hashes, with a salt per password, and at least 12 characters long.
- **Sessions:** a random token in a cookie (HttpOnly, SameSite=Strict, Secure over HTTPS, limited to `/admin`). The
  database keeps only a hash of it. A session lasts 14 days. Changing a password or turning an account off signs
  that person out everywhere.
- **Each change:** must carry the form's per-session token and come from the same site, which stops cross-site
  request forgery.
- **Failed sign-ins:** limited per email and per address. The answer never says whether an email has an account.
- **One site per account:** an account and its session work only on their own site's address.
- **Pages:** sent with `Cache-Control: no-store`, a Content Security Policy that allows no scripts, and no framing.

## What is not in the panel

Some settings are left out on purpose, to keep the panel short: house style, story ideas per day, and the
per-category and per-outlet daily limits. They keep their defaults (empty, and no limits), and can still be set with
`newspilot setting set`.

There is nothing for Search Console, analytics or Telegram: these are not part of the engine.
