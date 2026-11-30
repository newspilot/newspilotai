# PostgreSQL for Railway, with the same first-start setup as Docker Compose (the engine's two users, and Directus's
# database). Give the service a volume at /var/lib/postgresql/data.
FROM postgres:16.16-alpine
ENV PGDATA=/var/lib/postgresql/data/pgdata
COPY deploy/compose/initdb/10-roles.sh /docker-entrypoint-initdb.d/10-roles.sh
