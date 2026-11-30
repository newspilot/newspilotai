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

## The image

- **Name and tags:** `ghcr.io/newspilot/newspilotai`, published for amd64 and arm64 when a version is tagged
  (`v0.1.0` gives `0.1.0`, `0.1` and `latest`). Each release has signed build provenance and an SBOM.
- **Checked on pull requests:** every pull request that touches the engine builds it, without publishing it.
- **Running it:** the image runs as an unprivileged user. Its entry point is `newspilot`, so the command is the
  rest of the line (`worker run`, `serve`, `db upgrade`, ...).
- **Master key formats:** `NEWSPILOT_MASTER_KEY` may be written as 64 hex characters (`openssl rand -hex 32`),
  standard base64 (`openssl rand -base64 32`) or the URL-safe base64 that `newspilot secret new-master-key` prints.
