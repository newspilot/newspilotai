# newspilot

The engine of [NewsPilot AI](https://github.com/newspilot/newspilotai): **human-approved, source-cited news
automation.** It finds story ideas in the feeds you choose, researches each across several sources, drafts it, checks
it against those sources, and hands it to an editor in [Directus](https://directus.io). Nothing is published until a
person approves the final text, unless a site opts in to auto-publish, which is labelled.

It includes the worker that runs the pipeline, the admin panel, a built-in website, a newsletter and the command
line, for one site or many.

## Install

```bash
pipx install newspilot
```

or `uv tool install newspilot`, or `pip install newspilot`. It needs Python 3.12 or newer, PostgreSQL 16 or newer and
a Directus. The easiest way to get all three is the Docker Compose bundle in the repository:
[trying it on your computer](https://github.com/newspilot/newspilotai/blob/main/docs/local.md) or
[on a server](https://github.com/newspilot/newspilotai/blob/main/docs/deploy.md).

## Start

```bash
newspilot db upgrade
```

```bash
newspilot quickstart
```

`quickstart` creates your site, its first admin, NewsPilot AI's layout in Directus and its own Directus user, step by
step. Then run the worker and the web process (the website and the admin panel at `/admin`):

```bash
newspilot worker run
```

```bash
newspilot serve
```

The [install guide](https://github.com/newspilot/newspilotai/blob/main/docs/install.md) lists the environment
variables (the database addresses and the master key) and every command.

## Links

- [Documentation](https://github.com/newspilot/newspilotai/tree/main/docs)
- [Changelog](https://github.com/newspilot/newspilotai/blob/main/CHANGELOG.md)
- [Issues](https://github.com/newspilot/newspilotai/issues)

Licensed under the GNU Affero General Public License v3.0 (`AGPL-3.0-only`).
