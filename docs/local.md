# Trying NewsPilot AI on your computer

This guide runs the whole thing on your own computer with Docker: the engine, its database, Directus (the CMS
editors work in), the website and the admin panel. Nothing is reachable from outside your computer.

To put a site on a server instead, see [deploy.md](deploy.md).

## What you need

- **Docker** with Compose v2: Docker Desktop on macOS or Windows, or Docker Engine on Linux. On Windows, run the
  commands below in WSL (Ubuntu).
- **Git** and **OpenSSL** (both come with macOS and most Linux systems).
- **AI keys**, to have articles written:
  - an [OpenRouter](https://openrouter.ai) key, which runs every AI step;
  - an [Exa](https://exa.ai) key, which finds other coverage of a story for research.

  You can look around without them, and add them later in the admin panel.

## 1. Get the code

```bash
git clone https://github.com/newspilot/newspilotai.git
```

```bash
cd newspilotai
```

## 2. Make your local settings

This writes `deploy/compose/.env` with new random passwords and keys, set up for your computer: the website and admin
panel at `http://localhost:8000`, Directus at `http://localhost:8055`. Give it your site's short name (letters, digits
and dashes):

```bash
./deploy/compose/local-env.sh my-site
```

`.env` is ignored by Git, and only you can read it. The Directus admin is `admin@example.com`, and its password is
`DIRECTUS_ADMIN_PASSWORD` in that file. If you have AI keys for the whole installation, you can put them in
`NEWSPILOT_OPENROUTER_API_KEY` and `NEWSPILOT_EXA_API_KEY` there; or add them later in the admin panel.

To save typing, the commands below use this short name for Docker Compose with these settings:

```bash
alias np='docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env'
```

## 3. Start it

The first time, this builds the engine's image, which takes a few minutes:

```bash
np up -d --build
```

To also try the newsletter, start the test mail server too (section 7):

```bash
np --profile mail up -d --build
```

Check that everything is running. `migrate` runs once and exits; the others say `running`:

```bash
np ps -a
```

Directus needs a minute on its first start. It is ready when `http://localhost:8055` shows its sign-in page.

## 4. Set up your site

`newspilot quickstart` creates your site and your admin account, adds NewsPilot AI's layout to Directus, and creates
NewsPilot AI's own Directus user with only the access it needs. Press Enter to accept each suggested answer:

```bash
np exec web newspilot quickstart
```

It asks for:

| Question | What to answer |
|---|---|
| Site short name, name, language, time zone | Your site's details. The short name is already filled in from step 2 |
| Website domain | Leave it empty: on your computer, the site is shown at `localhost` |
| Your email, your name and a password | Your account for the admin panel (at least 12 characters) |
| Directus address | Press Enter for `http://directus:8055` (how the engine reaches Directus inside Docker) |
| A Directus admin's email and password | `admin@example.com`, and `DIRECTUS_ADMIN_PASSWORD` from `deploy/compose/.env`. Used once and never stored |
| OpenRouter and Exa keys | Paste them, or press Enter to skip and add them in the admin panel later |

You can run it again at any time: what already exists is kept.

## 5. Sign in to the admin panel

Open **http://localhost:8000/admin** and sign in. The setup wizard asks what the site covers and what it is for, its
logo, colours and font, and its categories. Every step can be skipped and changed later.

Then:

- **Directus** (http://localhost:8055, as `admin@example.com`): open **author** and rename "Demo Author" to a real
  person, with their real role and bio. Until you do, each article carries a warning. Articles never show made-up
  people.
- **AI & keys:** add your OpenRouter and Exa keys, if you skipped them.
- **Feeds & outlets:** add one or more RSS or Atom feeds to find story ideas in.

The website is at **http://localhost:8000**. It is empty until the first article is published.

## 6. Follow a story from idea to article

The worker runs in the background, a pass every minute: it reads the feeds, scores the ideas, and researches, drafts
and checks the ones you approve.

1. **Story ideas** (admin panel): the best ideas appear here after the feeds are read and scored. Choose a category,
   then **Approve** (or **Urgent**).
2. The worker researches the story and writes the article. If there is not enough coverage yet, it waits for more
   instead of writing a thin article.
3. The quality check runs. An article that passes goes to Directus as a **draft**; one that does not is held, with
   the reasons, on the dashboard.
4. **In Directus**, open the draft in **Articles**, read it, tick the review checklist and publish it. Publishing it
   there is your approval.
5. The article appears on **http://localhost:8000** within about a minute.

To run a pass right away instead of waiting:

```bash
np exec web newspilot worker once my-site
```

To watch what the worker does:

```bash
np logs -f worker
```

Other things to try in the admin panel: **Refresh an article** (paste an article's address once one is published),
**Publishing** (limits and auto-publish, which is off unless you turn it on) and **Advanced** (the quality gate).

## 7. Try the newsletter (optional)

Start the test mail server (`np --profile mail up -d`, section 3). Every email the engine sends then lands in
Mailpit at **http://localhost:8025** instead of a real inbox.

1. **Connections → Email (SMTP):** server `mailpit`, port `1025`, security **No encryption**, send from
   `news@example.com`. Save, then **Send a test email to me**, and look in Mailpit.
2. **Newsletter:** turn it on, choose **Daily** and a time that has just passed, and save.
3. **On the website:** sign up with any address in the footer. The confirmation email lands in Mailpit; open its
   link and confirm.
4. The newsletter goes out on the worker's next pass, if any article was published since the last one.

"No encryption" works only because `local-env.sh` set `NEWSPILOT_ALLOW_PRIVATE_SMTP=1`. On a real server, use your
email provider with STARTTLS or SSL ([newsletter.md](newsletter.md)).

## Stopping, starting and starting over

Stop everything (your data is kept):

```bash
np stop
```

Start it again:

```bash
np start
```

Start over with nothing: this **deletes** the database, Directus and every article.

```bash
np down -v
```

After `down -v`, keep `deploy/compose/.env` as it is and run `np up -d` and the quickstart again. Delete `.env`
too only if you also want new passwords.

## Updating

```bash
git pull
```

```bash
np up -d --build
```

Database changes are applied on their own before the worker and the website start.

## If something goes wrong

| What you see | What to do |
|---|---|
| "No site uses this address" | `NEWSPILOT_SITE` in `deploy/compose/.env` must be your site's short name. After changing it, run `np up -d` |
| The quickstart cannot reach Directus | Directus is still starting: wait a minute and run the quickstart again |
| "Directus did not accept that admin email and password" | Use `admin@example.com` and `DIRECTUS_ADMIN_PASSWORD` from `deploy/compose/.env`, as it was when Directus first started |
| A port is already in use | Set `WEB_PORT` or `DIRECTUS_PORT` in `deploy/compose/.env` to a free one, then `np up -d` |
| You forgot your admin password | `np exec web newspilot user password my-site you@example.com` |
| No story ideas appear | Check the feed's status on **Feeds & outlets**, the AI keys on **AI & keys**, and `np logs worker` |
| Ideas are approved but no article appears | Research waits until there is enough coverage. `np exec web newspilot lead list my-site --status approved` lists them; `np exec web newspilot research show my-site <id>` says what was found; `np logs worker` shows each pass |

## Running the engine from source

To change the engine's code, run PostgreSQL and Directus with Compose as above, and the engine from a Python virtual
environment instead. [install.md](install.md) has the commands, and [database.md](database.md) the database roles.
The tests need only PostgreSQL:

```bash
cd engine && python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```

```bash
NEWSPILOT_TEST_ADMIN_URL=postgresql://postgres:<password>@localhost:5432/postgres pytest
```
