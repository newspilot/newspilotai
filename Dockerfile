# syntax=docker/dockerfile:1
# NewsPilot AI engine: one image for every process.
#
#   docker build -t newspilotai .
#   docker run --rm newspilotai --help
#
# The same image runs the worker (`worker run`), the web process (`serve`: website, admin panel, Slack) and
# one-off commands (`db upgrade`, `tenant create`, ...). deploy/compose/ puts them together with PostgreSQL and
# Directus; see docs/deploy.md.

FROM python:3.12.16-slim-bookworm AS build
WORKDIR /src
COPY engine/pyproject.toml engine/README.md engine/LICENSE engine/NOTICE ./
COPY engine/src ./src
RUN pip install --no-cache-dir --upgrade "pip>=25,<27" \
 && pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12.16-slim-bookworm
LABEL org.opencontainers.image.title="NewsPilot AI" \
      org.opencontainers.image.description="Human-approved, source-cited news automation" \
      org.opencontainers.image.source="https://github.com/newspilot/newspilotai" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir /tmp/wheels/*.whl \
 && rm -rf /tmp/wheels \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin newspilot
USER newspilot
WORKDIR /home/newspilot
EXPOSE 8000
ENTRYPOINT ["newspilot"]
CMD ["--help"]
