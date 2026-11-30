# Deploying NewsPilot AI

One Docker image runs every part of the engine. One Docker Compose file puts it together with what an installation
needs:

| Service | What it does | Port |
|---|---|---|
| `postgres` | PostgreSQL 16: the engine's database, and Directus's in its own database | – |
| `migrate` | Brings the engine's database up to date, then exits. The other engine services wait for it | – |
| `worker` | Scouting, scoring, research, drafting, checks, images and publishing (`newspilot worker run`) | – |
| `web` | The website, the admin panel (`/admin`) and Slack button clicks (`newspilot serve`) | 8000 |
| `directus` | The CMS | 8055 |
| `caddy` | Optional (`--profile proxy`): HTTPS for both, with automatic certificates | 80, 443 |

Put both ports behind HTTPS, either with a reverse proxy of your own or your host's (Coolify does this for you).
The web process trusts the proxy's `X-Forwarded-Proto` header, so sign-in cookies are marked Secure over HTTPS.

## On any server with Docker

1. **Get the files and fill in the settings.** Make each password with `openssl rand -hex 24`, and the master key
   with `openssl rand -hex 32`. **Keep a copy of the master key somewhere safe:** without it, the keys stored for
   your sites cannot be read.

   ```bash
   git clone https://github.com/newspilot/newspilotai.git && cd newspilotai
   ```

   ```bash
   cp deploy/compose/.env.example deploy/compose/.env
   ```

2. **Start it.** The first time, this builds the image, or uses a published one if `NEWSPILOT_IMAGE` is set:

   ```bash
   docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env up -d
   ```

3. **Create your site and its first admin.** The password is asked for, and never typed on the command line:

   ```bash
   docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env exec web newspilot tenant create my-site "My Site"
   ```

   ```bash
   docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env exec web newspilot tenant domain my-site news.example.com
   ```

   ```bash
   docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env exec web newspilot user add my-site you@example.com "Your Name"
   ```

4. **Prepare Directus.** Sign in to Directus (port 8055) with the admin from `.env`. Then:

   - Add NewsPilot AI's layout. This asks for an admin token, which is used once and not stored:

     ```bash
     docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env exec web newspilot directus setup my-site --apply
     ```

   - Create a Directus user for NewsPilot AI only, and give it a static token. Editors keep their own accounts:
     that is how a person's approval is told apart from the engine's ([`directus.md`](directus.md)).

5. **Finish in the admin panel.** Open `https://news.example.com/admin` and sign in. The setup wizard asks for:
   - the site's details and what it is about;
   - the Directus address and token;
   - the logo, colours and font;
   - the categories.

   Then add feeds (**Feeds & outlets**), and AI keys if they are not set for the whole installation (**AI & keys**).

**Reaching Directus from the engine:**
- **Public address (recommended):** give the engine Directus's public `https://` address. The links in editors'
  Slack messages then open for them too.
- **Private address:** to use `http://directus:8055` inside the setup instead, set `NEWSPILOT_ALLOW_PRIVATE_CMS=1`.
- **Newsletter email:** the SMTP server must be a public address. For a mail server on a private network (or a
  local test server such as Mailpit), set `NEWSPILOT_ALLOW_PRIVATE_SMTP=1`.

**Updating:** pull the new version and run `up -d` again. Database migrations run on their own, before the worker
and the web process start.

**Backups:** back up the `postgres-data` volume (both databases) and the `directus-uploads` volume (logos and
images), and keep the master key with them.

## On Coolify

**From the Git repository (works now).** Create a new resource from a public or private Git repository, choose
**Docker Compose**, and set the file to `deploy/compose/docker-compose.yml`. Coolify then:
- builds the image;
- asks for the variables from `.env.example`;
- lets you give `web` and `directus` their domains, with HTTPS.

Then follow steps 3 to 5 above, using Coolify's terminal for the `web` service.

**From the template (after the first release).** `deploy/coolify/newspilotai.yaml` uses the published image. Paste
it into **Docker Compose Empty**. Coolify makes the passwords, the addresses and the database setup. You fill in only
`NEWSPILOT_MASTER_KEY` (`openssl rand -hex 32`) and the Directus admin email. The Directus admin password Coolify
makes is shown in the service's environment.

## Choosing a platform

| Platform | How | Database users | Directus's uploaded files |
|---|---|---|---|
| Any server with Docker, Coolify | Docker Compose (above) | two (the safer setup) | the server's disk |
| DigitalOcean | a Droplet set up by `deploy/digitalocean/cloud-init.yml` | two | the Droplet's disk |
| Railway | services from this repository (`deploy/railway/`) | two | a Railway volume |
| Render | the Blueprint `render.yaml` | one (one-user mode) | a Render disk (paid instances) |
| Heroku | the button (`app.json`, `heroku.yml`); Directus as its own app | one (one-user mode) | S3-compatible storage (Heroku has no disks) |

**Vercel and Netlify** cannot run NewsPilot AI. They run short-lived functions, and the engine needs an always-on
worker, a database and Directus.

**One-user mode** (`NEWSPILOT_SINGLE_DB_USER=1`) is for hosts whose database gives you a single user (Render,
Heroku):
- **What it does:** migrations and the running engine then use that one user.
- **What still holds:** sites are still kept apart, because row-level security is forced and applies even to the
  user that owns the tables.
- **What is lost:** one safety layer, a separate limited user for the running engine. The admin dashboard says so.
- **Where it can't run:** the engine refuses to start in this mode if the user is a superuser or bypasses row-level
  security.
- **Database address:** it uses the host's `DATABASE_URL` when `NEWSPILOT_DATABASE_URL` is not set.

## DigitalOcean

1. Choose two domains: one for the site (`news.example.com`) and one for Directus (`cms.example.com`).
2. Create a Droplet with Ubuntu 24.04 (2 GB of memory or more). Under **Advanced options**, **Add initialized
   user data**, paste `deploy/digitalocean/cloud-init.yml`, after setting the two domains and your email in it.
3. Point both domains' DNS A records at the Droplet's address.

The first boot installs Docker and makes `/opt/newspilotai/deploy/compose/.env` with fresh passwords and keys.
That file is readable only by root, and holds the Directus admin password. The first boot then starts everything
with HTTPS from Caddy (Let's Encrypt). Ports 8000 and 8055 stay private. Then continue from step 3 of "On any server
with Docker", using `ssh` and `cd /opt/newspilotai`.

The same files work on any Ubuntu server: run `deploy/digitalocean/first-boot.sh` with a settings file like the
one in `cloud-init.yml`.

## Railway

Railway builds multi-service templates in its dashboard, so this repository gives the pieces. Create a project
from this repository with five services:

| Service | Source | Config file | Volume | Variables |
|---|---|---|---|---|
| `postgres` | this repository | `deploy/railway/postgres.json` | `/var/lib/postgresql/data` | `POSTGRES_PASSWORD`, `NEWSPILOT_OWNER_PASSWORD`, `NEWSPILOT_APP_PASSWORD`, `DIRECTUS_DB_PASSWORD` |
| `web` | this repository | `deploy/railway/web.json` | – | engine variables (below), and a public domain |
| `worker` | this repository | `deploy/railway/worker.json` | – | engine variables |
| `directus` | image `directus/directus:12.6.1` | – | `/directus/uploads` | as in `deploy/compose/docker-compose.yml`, with `DB_HOST=${{postgres.RAILWAY_PRIVATE_DOMAIN}}`, and a public domain |

Engine variables:
- `NEWSPILOT_DATABASE_URL=postgresql://newspilot_app:${{postgres.NEWSPILOT_APP_PASSWORD}}@${{postgres.RAILWAY_PRIVATE_DOMAIN}}:5432/newspilot`
- `NEWSPILOT_MIGRATION_DATABASE_URL`: the same, with `newspilot_owner` and its password
- `NEWSPILOT_MASTER_KEY`: `openssl rand -hex 32`
- `FORWARDED_ALLOW_IPS=*`

To get a "Deploy on Railway" button, publish the project as a template from Railway's dashboard.

## Render

Use **New > Blueprint** with this repository, or the link
`https://render.com/deploy?repo=https://github.com/newspilot/newspilotai`. `render.yaml` creates:
- the web service and the worker;
- Directus, with its files on a disk (which needs a paid instance type);
- two PostgreSQL databases.

Render generates the master key and the Directus secret and admin password. Fill in the Directus admin email and
its public address (`PUBLIC_URL`, the Directus service's URL). The engine runs in one-user mode.

## Heroku

**The engine.** The **Deploy to Heroku** button reads `app.json`:
`https://heroku.com/deploy?template=https://github.com/newspilot/newspilotai`. It creates:
- the web and worker dynos, from the Dockerfile (`heroku.yml`);
- Heroku Postgres;
- a generated master key.

Migrations run in the release phase. The engine runs in one-user mode.

**Directus** runs as a second Heroku app, from `deploy/heroku/directus`:

```bash
heroku create my-site-cms --stack container
```

```bash
heroku addons:create heroku-postgresql:essential-0 --app my-site-cms
```

```bash
heroku config:set --app my-site-cms DB_CLIENT=pg DB_SSL__REJECT_UNAUTHORIZED=false SECRET="$(openssl rand -hex 32)" ADMIN_EMAIL=you@example.com ADMIN_PASSWORD="$(openssl rand -hex 16)" PUBLIC_URL=https://my-site-cms.herokuapp.com STORAGE_LOCATIONS=s3 STORAGE_S3_DRIVER=s3 STORAGE_S3_BUCKET=your-bucket STORAGE_S3_REGION=your-region STORAGE_S3_ENDPOINT=https://your-s3-endpoint
```

```bash
heroku config:set --app my-site-cms STORAGE_S3_KEY=your-access-key STORAGE_S3_SECRET=your-secret-key
```

Then set `DB_CONNECTION_STRING` to the app's `DATABASE_URL` (`heroku config:get DATABASE_URL --app my-site-cms`), and
deploy the folder with `git subtree push --prefix deploy/heroku/directus heroku main`, or with
`heroku container:push web` from that folder.

Heroku has no disks, so Directus keeps uploaded files in S3-compatible storage: AWS S3, DigitalOcean Spaces,
Cloudflare R2 or Backblaze B2. Use a bucket that only Directus can write to.

## The image

- **Name and tags:** `ghcr.io/newspilot/newspilotai`, published for amd64 and arm64 when a version is tagged
  (`v0.1.0` gives `0.1.0`, `0.1` and `latest`). Each release has signed build provenance and an SBOM.
- **Checked on pull requests:** every pull request that touches the engine builds it, without publishing it.
- **Running it:** the image runs as an unprivileged user. Its entry point is `newspilot`, so the command is the
  rest of the line (`worker run`, `serve`, `db upgrade`, ...).
- **Master key formats:** `NEWSPILOT_MASTER_KEY` may be written as 64 hex characters (`openssl rand -hex 32`),
  standard base64 (`openssl rand -base64 32`) or the URL-safe base64 that `newspilot secret new-master-key` prints.
