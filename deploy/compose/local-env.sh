#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Writes deploy/compose/.env for trying NewsPilot AI on your own computer: random passwords and keys, Directus at
# http://localhost:8055, the website and admin panel at http://localhost:8000, ports open to this computer only.
#
#   ./deploy/compose/local-env.sh [site-short-name]
#
# Not for a server: see docs/deploy.md for that. It never overwrites an existing .env.
set -eu
cd "$(dirname "$0")"
if [ -e .env ]; then
  echo "deploy/compose/.env already exists; it was left as it is. Delete it first to make a new one." >&2
  exit 1
fi
command -v openssl >/dev/null 2>&1 || { echo "openssl is needed to make the passwords" >&2; exit 1; }
site="${1:-my-site}"
case "$site" in
  *[!a-z0-9-]*|-*|"") echo "the site's short name may use only a-z, 0-9 and -" >&2; exit 1 ;;
esac
hex() { openssl rand -hex "$1"; }
umask 077
cat > .env <<ENV
# Made by local-env.sh for local testing. Never commit this file.
POSTGRES_PASSWORD=$(hex 24)
NEWSPILOT_OWNER_PASSWORD=$(hex 24)
NEWSPILOT_APP_PASSWORD=$(hex 24)
DIRECTUS_DB_PASSWORD=$(hex 24)
NEWSPILOT_MASTER_KEY=$(hex 32)
DIRECTUS_SECRET=$(hex 32)
DIRECTUS_ADMIN_EMAIL=admin@example.com
DIRECTUS_ADMIN_PASSWORD=$(hex 12)
DIRECTUS_PUBLIC_URL=http://localhost:8055
NEWSPILOT_ALLOW_PRIVATE_CMS=1
NEWSPILOT_ALLOW_PRIVATE_SMTP=1
NEWSPILOT_SITE=$site
BIND_ADDRESS=127.0.0.1
# Optional: the installation's AI keys (or add them in the admin panel, under AI & keys).
NEWSPILOT_OPENROUTER_API_KEY=
NEWSPILOT_EXA_API_KEY=
ENV
echo "Wrote deploy/compose/.env (readable by you only)."
echo "Directus admin: admin@example.com; its password is DIRECTUS_ADMIN_PASSWORD in that file."
echo "Next: docker compose -f deploy/compose/docker-compose.yml --env-file deploy/compose/.env up -d --build"
