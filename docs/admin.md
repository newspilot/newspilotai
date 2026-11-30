# The admin panel

A simple admin panel for each site, at **/admin on the site's own address** (served by `newspilot serve`, like the
website). It is plain HTML forms, with no scripts, so it works in any browser and on a phone.

## Who can sign in

Each person has their own account (email and password) for one site. Every change they make is recorded in the
audit log under their name.

| Role | Can |
|---|---|
| **Editor** | See the status, decide story ideas, manage sources and outlets, choose the author of each category |
| **Admin** | All of that, plus settings, publishing modes, connections, AI keys and models, and people |

Create the first admin from the command line. The password is asked for and never typed on the command line:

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

## Pages

| Page | What is on it |
|---|---|
| Status | What needs attention (a rejected key, no Directus, no domain, the demo author still in use), how many ideas and articles are waiting, and the worker's last pass |
| Story ideas | Ideas waiting for an editor, with Approve, Urgent and Reject. The same as the Slack buttons, so a site works without Slack too |
| Sources | Feeds to read; outlet rules (allow, block, link only) and press images |
| Categories and authors | The default author; each category's author (several categories can share one) and, for admins, who approves its final articles |
| Settings | The settings chosen for the panel, in groups: site, website, publishing, story ideas, quality, links and running ([`settings.md`](settings.md)) |
| Connections | Directus, Slack (with a "send a test message" button) and the website's domain |
| AI | The site's OpenRouter and Exa keys, and the model for each step |
| People | Who can sign in, their roles; add people, turn accounts off |
| Your account | Change your own password |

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
