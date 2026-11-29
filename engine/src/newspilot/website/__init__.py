# SPDX-License-Identifier: AGPL-3.0-only
"""The built-in website: a simple, fast news site that shows what the site's Directus has published.

It is served by `newspilot serve`, next to the Slack endpoint. Each request is matched to its site by host name
(tenants.domain). Pages are rendered on the server from short-lived caches of Directus content, so new articles
appear within about a minute. See docs/website.md.
"""
