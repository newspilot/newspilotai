#!/usr/bin/env bash
# Makes /opt/newspilotai/deploy/compose/.env with fresh passwords and keys, then starts everything with HTTPS.
# Run once, as root, by cloud-init.yml. Safe to run again: an existing .env is never overwritten.
set -euo pipefail

settings="${1:?usage: first-boot.sh SETTINGS_FILE}"
dir="$(cd "$(dirname "$0")/../compose" && pwd)"
env_file="$dir/.env"
# shellcheck disable=SC1090
. "$settings"
: "${SITE_DOMAIN:?set SITE_DOMAIN}" "${CMS_DOMAIN:?set CMS_DOMAIN}" "${DIRECTUS_ADMIN_EMAIL:?set DIRECTUS_ADMIN_EMAIL}"

if [ ! -f "$env_file" ]; then
  umask 077
  {
    for name in POSTGRES_PASSWORD NEWSPILOT_OWNER_PASSWORD NEWSPILOT_APP_PASSWORD DIRECTUS_DB_PASSWORD; do
      echo "$name=$(openssl rand -hex 24)"
    done
    echo "NEWSPILOT_MASTER_KEY=$(openssl rand -hex 32)"
    echo "DIRECTUS_SECRET=$(openssl rand -hex 32)"
    echo "DIRECTUS_ADMIN_EMAIL=$DIRECTUS_ADMIN_EMAIL"
    echo "DIRECTUS_ADMIN_PASSWORD=$(openssl rand -hex 16)"
    echo "DIRECTUS_PUBLIC_URL=https://$CMS_DOMAIN"
    echo "SITE_DOMAIN=$SITE_DOMAIN"
    echo "CMS_DOMAIN=$CMS_DOMAIN"
    echo "BIND_ADDRESS=127.0.0.1"
  } > "$env_file"
fi

docker compose -f "$dir/docker-compose.yml" --env-file "$env_file" --profile proxy up -d --build
