# SPDX-License-Identifier: AGPL-3.0-only
"""Command-line administration.

  newspilot quickstart                          set up a site in one step: the site, its first admin, Directus,
                                                NewsPilot AI's own Directus user, and AI keys (asks as it goes)
  newspilot db upgrade                          run migrations (as NEWSPILOT_MIGRATION_DATABASE_URL)
  newspilot tenant create SLUG "Name"           add a publication
  newspilot tenant list                         list active publications
  newspilot user add SLUG EMAIL "Name" [--role admin|editor]   someone who can sign in to /admin (password asked)
  newspilot user list SLUG                      who can sign in to the admin panel
  newspilot user password SLUG EMAIL            set a new password (asked); signs them out everywhere
  newspilot user disable|enable SLUG EMAIL
  newspilot tenant domain SLUG DOMAIN           the built-in website's address, for example news.example.com
  newspilot secret new-master-key               print a new value for NEWSPILOT_MASTER_KEY
  newspilot secret set SLUG NAME                store a secret; the value is read from standard input
  newspilot secret list SLUG                    list secrets (names, status, fingerprints; never values)
  newspilot setting list SLUG                   show the site's settings, with their help text
  newspilot setting set SLUG KEY VALUE          change a setting ("none" clears it back to its default)
  newspilot source add SLUG URL [--name NAME]   watch a feed for story ideas
  newspilot source list SLUG                    feeds, with their last fetch status
  newspilot source enable|disable|remove SLUG ID
  newspilot outlet set SLUG DOMAIN RULE         allow, block or link_only (cite and link, never use the text)
  newspilot outlet list SLUG
  newspilot outlet remove SLUG DOMAIN
  newspilot outlet press SLUG DOMAIN on|off      allow this outlet's own images (a newsroom's press images)
  newspilot scout run SLUG                      read every enabled feed now and create leads
  newspilot score run SLUG                      score new story ideas and shortlist the best (needs an AI key)
  newspilot lead list SLUG [--status STATUS]    story ideas, best first (default: shortlisted)
  newspilot category set SLUG CAT "Name" [--description TEXT]
  newspilot category list SLUG
  newspilot category mode SLUG CAT human|auto|site   who approves articles in this category ("site" follows the site)
  newspilot research run SLUG LEAD_ID           gather sources for an approved lead (needs an Exa key)
  newspilot research show SLUG LEAD_ID          the sources gathered, and whether they are enough to write from
  newspilot draft run SLUG LEAD_ID [--regenerate]   write and line-edit the article (needs an AI key)
  newspilot check run SLUG ARTICLE_ID           quality check: fix, then pass to review, auto-approve, or hold
  newspilot worker run [--tick SECONDS]         run every site's pipeline, pass after pass (stop with Ctrl+C)
  newspilot worker once [SLUG]                  one pass (for one site, or all)
  newspilot serve [--host HOST] [--port PORT]   the web process: Slack button clicks at /slack/SLUG/interactions
  newspilot slack test SLUG                     check the site's Slack setup by posting a short message
  newspilot directus setup SLUG [--apply]       add the publishing layout and a demo author (asks for an admin token)
  newspilot directus sync SLUG                  read categories and authors from Directus now
  newspilot directus user SLUG                  create NewsPilot AI's own Directus user (only the access it needs) and
                                                store its token; asks for a Directus admin's email and password once
  newspilot author list SLUG                    the site's authors (from Directus), with the default marked
  newspilot author default SLUG AUTHOR          the byline for categories without their own author
  newspilot category author SLUG CAT AUTHOR|none   who writes for a category (several may share one author)

Secret values are never accepted as command-line arguments, because those end up in shell history and process
lists.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import textwrap
import uuid

from newspilot import (
    __version__,
    categories,
    config,
    leads,
    migrations,
    publish_mode,
    scoring,
    scout,
    settings,
    settings_registry,
    sources,
)
from newspilot.db import Tenant, make_engine, make_session_factory
from newspilot.secret_store import LocalKeyProvider, SecretStore, new_master_key
from newspilot.tenancy import TenantContext, active_tenant_ids, create_tenant, tenant_id_for_slug, tenant_session


def _sessions():
    engine = make_engine(config.database_url())
    if config.single_user():
        with engine.connect() as c:
            config.check_single_user(c)
    return make_session_factory(engine)


def _actor() -> str:
    return f"cli:{getpass.getuser()}"


def _context(sessions, slug: str) -> TenantContext:
    tenant_id = tenant_id_for_slug(sessions, slug)
    if tenant_id is None:
        raise SystemExit(f"no tenant with slug {slug!r}")
    return TenantContext(tenant_id, actor=_actor())


def _read_secret(name: str) -> str:
    interactive = sys.stdin.isatty()
    value = (getpass.getpass(f"Value for {name} (input hidden): ") if interactive else sys.stdin.read()).strip()
    if not value:
        raise SystemExit("no value given")
    return value


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["newspilot"]:  # some hosts pass "newspilot serve" as arguments to the image's entry point
        argv = argv[1:]
    parser = argparse.ArgumentParser(prog="newspilot", description="NewsPilot AI administration")
    parser.add_argument("--version", action="version", version=f"newspilot {__version__}")
    sub = parser.add_subparsers(dest="group", required=True)

    quick = sub.add_parser("quickstart", help="set up a site, its first admin and Directus in one step")
    for flag, what in (("--slug", "the site's short name (default: $NEWSPILOT_SITE or my-site)"),
                       ("--name", "the site's name"), ("--language", "language code, for example en"),
                       ("--timezone", "for example Asia/Kolkata (default: UTC)"),
                       ("--domain", "the website's host name; leave out for local testing"),
                       ("--admin-email", "the first admin's email"), ("--admin-name", "the first admin's name"),
                       ("--directus-url", "Directus as the engine reaches it (in Compose: http://directus:8055)"),
                       ("--directus-admin-email", "a Directus admin's email (default: $DIRECTUS_ADMIN_EMAIL)"),
                       ):  # fmt: skip
        quick.add_argument(flag, help=what)
    quick.add_argument("--no-keys", action="store_true", help="do not ask for AI keys (add them in the admin panel)")

    db = sub.add_parser("db").add_subparsers(dest="cmd", required=True)
    db.add_parser("upgrade", help="run database migrations")

    tenant = sub.add_parser("tenant").add_subparsers(dest="cmd", required=True)
    t_create = tenant.add_parser("create", help="add a publication")
    t_create.add_argument("slug")
    t_create.add_argument("name")
    t_domain = tenant.add_parser("domain", help="set the built-in website's address")
    t_domain.add_argument("slug")
    t_domain.add_argument("domain", help="a host name such as news.example.com, or none")
    tenant.add_parser("list", help="list active publications")

    secret = sub.add_parser("secret").add_subparsers(dest="cmd", required=True)
    secret.add_parser("new-master-key", help="print a new master key")
    s_set = secret.add_parser("set", help="store a secret (value from standard input)")
    s_set.add_argument("slug")
    s_set.add_argument("name")
    s_list = secret.add_parser("list", help="list a tenant's secrets")
    s_list.add_argument("slug")

    setting = sub.add_parser("setting").add_subparsers(dest="cmd", required=True)
    g_list = setting.add_parser("list", help="show settings with their help text")
    g_list.add_argument("slug")
    g_set = setting.add_parser("set", help="change a setting")
    g_set.add_argument("slug")
    g_set.add_argument("key")
    g_set.add_argument("value")

    source = sub.add_parser("source").add_subparsers(dest="cmd", required=True)
    o_add = source.add_parser("add", help="watch a feed")
    o_add.add_argument("slug")
    o_add.add_argument("url")
    o_add.add_argument("--name")
    source.add_parser("list", help="list feeds").add_argument("slug")
    for cmd in ("enable", "disable", "remove"):
        p = source.add_parser(cmd, help=f"{cmd} a feed")
        p.add_argument("slug")
        p.add_argument("source_id", type=uuid.UUID)

    outlet = sub.add_parser("outlet").add_subparsers(dest="cmd", required=True)
    r_set = outlet.add_parser("set", help="set a rule for an outlet (domain)")
    r_set.add_argument("slug")
    r_set.add_argument("domain")
    r_set.add_argument("rule", choices=["allow", "block", "link_only"])
    r_set.add_argument("--note")
    outlet.add_parser("list", help="list outlet rules").add_argument("slug")
    r_press = outlet.add_parser("press", help="allow or stop using an outlet's own press images")
    r_press.add_argument("slug")
    r_press.add_argument("domain")
    r_press.add_argument("state", choices=["on", "off"])
    r_rm = outlet.add_parser("remove", help="remove an outlet rule")
    r_rm.add_argument("slug")
    r_rm.add_argument("domain")

    scouting = sub.add_parser("scout").add_subparsers(dest="cmd", required=True)
    scouting.add_parser("run", help="scout every enabled feed now").add_argument("slug")

    score = sub.add_parser("score").add_subparsers(dest="cmd", required=True)
    score.add_parser("run", help="score new story ideas").add_argument("slug")

    lead = sub.add_parser("lead").add_subparsers(dest="cmd", required=True)
    l_list = lead.add_parser("list", help="list story ideas")
    l_list.add_argument("slug")
    l_list.add_argument("--status", default="shortlisted")

    research_cmd = sub.add_parser("research").add_subparsers(dest="cmd", required=True)
    for cmd in ("run", "show"):
        p = research_cmd.add_parser(cmd, help=f"{cmd} research for a lead")
        p.add_argument("slug")
        p.add_argument("lead_id", type=uuid.UUID)

    draft_cmd = sub.add_parser("draft").add_subparsers(dest="cmd", required=True)
    d_run = draft_cmd.add_parser("run", help="draft an approved, researched lead")
    d_run.add_argument("slug")
    d_run.add_argument("lead_id", type=uuid.UUID)
    d_run.add_argument("--regenerate", action="store_true", help="write a new revision of an existing article")

    check_cmd = sub.add_parser("check").add_subparsers(dest="cmd", required=True)
    k_run = check_cmd.add_parser("run", help="run the quality check on an article")
    k_run.add_argument("slug")
    k_run.add_argument("article_id", type=uuid.UUID)

    worker_cmd = sub.add_parser("worker").add_subparsers(dest="cmd", required=True)
    w_run = worker_cmd.add_parser("run", help="run the worker until stopped")
    w_run.add_argument("--tick", type=float, default=60.0, help="seconds between passes (default 60)")
    worker_cmd.add_parser("once", help="one pass").add_argument("slug", nargs="?")

    user_cmd = sub.add_parser("user").add_subparsers(dest="cmd", required=True)
    u_add = user_cmd.add_parser("add", help="add someone who can sign in to the admin panel")
    u_add.add_argument("slug")
    u_add.add_argument("email")
    u_add.add_argument("name")
    u_add.add_argument("--role", choices=["admin", "editor"], default="admin")
    user_cmd.add_parser("list", help="list the admin panel's people").add_argument("slug")
    for name in ("password", "disable", "enable"):
        u = user_cmd.add_parser(name)
        u.add_argument("slug")
        u.add_argument("email")

    serve = sub.add_parser("serve", help="run the web process (Slack button clicks)")
    serve.add_argument("--host", default="0.0.0.0", help="address to listen on (default 0.0.0.0)")  # noqa: S104
    serve.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8000),
                       help="port (default: $PORT if set, else 8000)")  # fmt: skip
    directus_cmd = sub.add_parser("directus").add_subparsers(dest="cmd", required=True)
    d_setup = directus_cmd.add_parser("setup", help="add the publishing layout to the site's Directus")
    d_setup.add_argument("slug")
    d_setup.add_argument("--apply", action="store_true", help="make the changes (without it, only list them)")
    directus_cmd.add_parser("sync", help="read categories and authors from Directus").add_argument("slug")
    d_user = directus_cmd.add_parser("user", help="create NewsPilot AI's own Directus user and store its token")
    d_user.add_argument("slug")
    d_user.add_argument("--admin-email", help="a Directus admin's email (default: $DIRECTUS_ADMIN_EMAIL)")
    author_cmd = sub.add_parser("author").add_subparsers(dest="cmd", required=True)
    author_cmd.add_parser("list", help="list the site's authors").add_argument("slug")
    a_default = author_cmd.add_parser("default", help="set the default author")
    a_default.add_argument("slug")
    a_default.add_argument("author")
    slack_cmd = sub.add_parser("slack").add_subparsers(dest="cmd", required=True)
    slack_cmd.add_parser("test", help="post a test message to the site's channel").add_argument("slug")

    category = sub.add_parser("category").add_subparsers(dest="cmd", required=True)
    c_author = category.add_parser("author", help="who writes for a category")
    c_author.add_argument("slug")
    c_author.add_argument("category")
    c_author.add_argument("author", help="an author's slug, or none for the site's default")
    c_set = category.add_parser("set", help="add or update a category")
    c_set.add_argument("slug")
    c_set.add_argument("category")
    c_set.add_argument("name")
    c_set.add_argument("--description")
    category.add_parser("list", help="list categories").add_argument("slug")
    c_mode = category.add_parser("mode", help="who approves articles in a category")
    c_mode.add_argument("slug")
    c_mode.add_argument("category")
    c_mode.add_argument("mode", choices=["human", "auto", "site"])

    args = parser.parse_args(argv)

    if args.group == "quickstart":
        _quickstart_command(args)
    elif args.group == "db":
        migrations.upgrade()
        print("database is up to date")
    elif args.group == "tenant" and args.cmd == "create":
        tenant_id = create_tenant(_sessions(), args.slug, args.name)
        print(f"created tenant {args.slug} ({tenant_id})")
    elif args.group == "tenant" and args.cmd == "domain":
        import sqlalchemy.exc

        sessions = _sessions()
        ctx = _context(sessions, args.slug)
        domain = None if args.domain.lower() == "none" else args.domain.strip().lower().rstrip(".")
        if domain and domain.startswith(("http://", "https://")):
            raise SystemExit("give the host name only, for example news.example.com")
        try:
            with tenant_session(sessions, ctx) as session:
                session.get(Tenant, ctx.tenant_id).domain = domain
                session.flush()
                from newspilot import audit

                audit.record(session, "tenant.domain", target_type="tenant", target_id=args.slug,
                             details={"domain": domain})  # fmt: skip
        except sqlalchemy.exc.IntegrityError as e:
            raise SystemExit(f"{domain!r} is not a valid host name, or another site already uses it") from e
        print(f"{args.slug}: website at https://{domain}/" if domain else f"{args.slug}: no website address")
    elif args.group == "tenant" and args.cmd == "list":
        sessions = _sessions()
        for tenant_id in active_tenant_ids(sessions):
            with tenant_session(sessions, TenantContext(tenant_id, actor=_actor())) as session:
                row = session.get(Tenant, tenant_id)
                print(f"{row.slug}\t{row.name}\t{tenant_id}")
    elif args.group == "secret" and args.cmd == "new-master-key":
        print(new_master_key())
    elif args.group == "secret" and args.cmd == "set":
        sessions = _sessions()
        store = SecretStore(LocalKeyProvider.from_env())
        with tenant_session(sessions, _context(sessions, args.slug)) as session:
            info = store.put(session, args.name, _read_secret(args.name))
        print(f"stored {info.name} (fingerprint {info.fingerprint}, status {info.status})")
    elif args.group == "secret" and args.cmd == "list":
        sessions = _sessions()
        store = SecretStore(None)  # listing never decrypts, so it needs no master key
        with tenant_session(sessions, _context(sessions, args.slug)) as session:
            for info in store.list(session):
                print(f"{info.name}\t{info.status}\t{info.fingerprint}\t{info.updated_at:%Y-%m-%d %H:%M}")
    elif args.group == "setting" and args.cmd == "list":
        sessions = _sessions()
        with tenant_session(sessions, _context(sessions, args.slug)) as session:
            views = settings.describe(session)
        print(render_settings(views))
    elif args.group == "setting" and args.cmd == "set":
        sessions = _sessions()
        if settings_registry.definition(args.key) is None:
            raise SystemExit(f"unknown setting {args.key!r}; see `newspilot setting list {args.slug}`")
        try:
            with tenant_session(sessions, _context(sessions, args.slug)) as session:
                settings.put(session, args.key, args.value)
                value = settings.get(session, args.key)
        except settings.InvalidSettingError as e:
            raise SystemExit(str(e)) from e
        print(f"{args.key} = {_show(value)}")
    elif args.group in ("source", "outlet", "scout"):
        _sources_command(args)
    elif args.group in ("directus", "author") or (args.group == "category" and args.cmd == "author"):
        _publishing_command(args)
    elif args.group in ("score", "lead", "category"):
        _ideas_command(args)
    elif args.group == "research":
        _research_command(args)
    elif args.group == "worker":
        _worker_command(args)
    elif args.group == "user":
        _user_command(args)
    elif args.group == "serve":
        import logging

        import uvicorn

        from newspilot.web import create_app

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        uvicorn.run(create_app(_sessions()), host=args.host, port=args.port, proxy_headers=True)
    elif args.group == "slack":
        from newspilot import slack

        sessions = _sessions()
        try:
            team = slack.send_test_message(sessions, _context(sessions, args.slug))
        except (slack.SlackNotReady, slack.SlackError) as e:
            raise SystemExit(str(e)) from e
        print(f"connected to the Slack workspace {team!r}: a test message was posted to the channel")
    elif args.group == "check":
        from newspilot import gate
        from newspilot.llm.client import LLMClient

        sessions = _sessions()
        ctx = _context(sessions, args.slug)
        # The pipeline runs this as the system; from the CLI it runs as you, so it never auto-approves.
        try:
            r = gate.check_article(sessions, ctx, args.article_id, LLMClient())
        except gate.GateError as e:
            raise SystemExit(str(e)) from e
        print(f"{r.outcome}: score {r.score}, information gain {r.gain}, fix rounds {r.fix_rounds}")
        if r.reason:
            print(f"  {r.reason}")
        for issue in r.issues[:10]:
            where = f" (paragraph {issue.get('block')})" if issue.get("block") else ""
            print(f"  - {issue.get('severity')}: {issue.get('message') or issue.get('problem')}{where}")
    elif args.group == "draft":
        from newspilot import drafting
        from newspilot.llm.client import LLMClient

        sessions = _sessions()
        try:
            r = drafting.draft_lead(
                sessions, _context(sessions, args.slug), args.lead_id, LLMClient(), regenerate=args.regenerate
            )
        except drafting.DraftError as e:
            raise SystemExit(str(e)) from e
        print(f"{r.status}: article {r.article_id or '-'}, {r.words} words")
        for note in r.notes:
            print(f"  {note}")
    return 0


def _ask(label: str, given: str | None, default: str | None = None, *, required: bool = True) -> str | None:
    """A value from the command line, else asked (with a default), else the default."""
    if given:
        return given.strip()
    if sys.stdin.isatty():
        hint = f" [{default}]" if default else (" (optional)" if not required else "")
        value = input(f"{label}{hint}: ").strip() or (default or "")
    else:
        value = default or ""
    if required and not value:
        raise SystemExit(f"{label}: a value is needed (give it as an option when not running interactively)")
    return value or None


def _ask_secret(label: str, *, env: str | None = None, required: bool = True, confirm: bool = False) -> str | None:
    if env and os.environ.get(env):
        return os.environ[env]
    if not sys.stdin.isatty():
        if required:
            raise SystemExit(f"{label}: run this in a terminal to type it" + (f", or set {env}" if env else ""))
        return None
    value = getpass.getpass(f"{label} (input hidden{'' if required else ', Enter to skip'}): ").strip()
    if confirm and value and getpass.getpass("Again, to check: ").strip() != value:
        raise SystemExit("the two did not match; nothing was changed")
    if required and not value:
        raise SystemExit(f"{label}: a value is needed")
    return value or None


def _quickstart_command(args) -> None:
    import secrets as pysecrets
    import zoneinfo

    import sqlalchemy.exc

    from newspilot import directus, quickstart
    from newspilot.admin import auth
    from newspilot.secret_store import SecretValue

    if os.environ.get("NEWSPILOT_MIGRATION_DATABASE_URL"):
        migrations.upgrade()
    sessions = _sessions()
    print("NewsPilot AI quickstart. Press Enter to accept a [default].\n")
    slug = _ask("Site short name (letters, digits, dashes)", args.slug, os.environ.get("NEWSPILOT_SITE") or "my-site")
    name = _ask("Site name", args.name, "My Site")
    language = _ask("Language code", args.language, "en")
    timezone = _ask("Time zone", args.timezone, os.environ.get("TZ") or "UTC")
    try:
        zoneinfo.ZoneInfo(timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as e:
        raise SystemExit(f"{timezone!r} is not a time zone; use a name such as Asia/Kolkata") from e
    domain = _ask("Website domain, for example news.example.com (leave empty to test locally)", args.domain,
                  required=False)  # fmt: skip
    if domain and ("/" in domain or ":" in domain):
        raise SystemExit("give the host name only, for example news.example.com")
    email = _ask("Your email (to sign in to the admin panel)", args.admin_email)
    admin_name = _ask("Your name", args.admin_name, email.split("@")[0].replace(".", " ").title())
    password = None
    generated = False
    if not quickstart.admin_exists(sessions, slug, email):
        typed = _ask_secret(f"Choose an admin password (at least {auth.MIN_PASSWORD} characters)", required=False,
                            confirm=True)  # fmt: skip
        if typed is None:
            typed, generated = pysecrets.token_urlsafe(15), True
        password = SecretValue(typed)
    private = os.environ.get(directus.ALLOW_PRIVATE_ENV) == "1"
    directus_url = _ask("Directus address, as the engine reaches it", args.directus_url,
                        "http://directus:8055" if private else None)  # fmt: skip
    directus_email = _ask("A Directus admin's email", args.directus_admin_email, os.environ.get("DIRECTUS_ADMIN_EMAIL"))
    directus_password = SecretValue(_ask_secret("That Directus admin's password", env="DIRECTUS_ADMIN_PASSWORD"))
    keys: dict[str, SecretValue | None] = {"openrouter": None, "exa": None}
    if not args.no_keys:
        for provider, purpose in (("openrouter", "OpenRouter key (runs every AI step)"),
                                  ("exa", "Exa key (finds other coverage for research)")):  # fmt: skip
            if os.environ.get(f"NEWSPILOT_{provider.upper()}_API_KEY"):
                print(f"{purpose}: the installation's key is used.")
                continue
            value = _ask_secret(purpose, required=False)
            keys[provider] = SecretValue(value) if value else None
    answers = quickstart.Answers(
        slug=slug, name=name, language=language, timezone=timezone, domain=domain, admin_email=email,
        admin_name=admin_name, admin_password=password, directus_url=directus_url, directus_email=directus_email,
        directus_password=directus_password, openrouter_key=keys["openrouter"], exa_key=keys["exa"],
    )  # fmt: skip
    print()
    try:
        quickstart.run(sessions, answers, actor=_actor(), store=SecretStore(LocalKeyProvider.from_env()))
    except (directus.DirectusError, auth.AuthError, settings.InvalidSettingError, ValueError) as e:
        raise SystemExit(f"stopped: {e}") from e
    except sqlalchemy.exc.IntegrityError as e:
        raise SystemExit("stopped: that domain is used by another site, or the short name is not valid") from e
    where = f"https://{domain}" if domain else f"http://localhost:{os.environ.get('WEB_PORT', '8000')}"
    print(f"\nDone. Next:\n  1. Open {where}/admin and sign in as {email}"
          + (f" with this password, shown only now: {password.reveal()}" if generated else "")
          + ".\n     The setup wizard asks what the site covers, its look and its categories."
          + "\n  2. In Directus, rename the demo author to a real person (author)."
          + "\n  3. Add feeds under Feeds & outlets. The worker finds story ideas on its next pass."
          + ("" if domain or os.environ.get("NEWSPILOT_SITE") == slug else
             f"\n  For local testing, set NEWSPILOT_SITE={slug} (in deploy/compose/.env) so the website and admin "
             "panel show this site on any address."))  # fmt: skip


def _user_command(args) -> None:
    from sqlalchemy import select

    from newspilot.admin import auth
    from newspilot.db import PanelUser

    sessions = _sessions()
    ctx = _context(sessions, args.slug)
    try:
        if args.cmd == "add":
            password = _read_secret(f"{args.email}'s password (at least {auth.MIN_PASSWORD} characters)")
            with tenant_session(sessions, ctx) as s:
                user = auth.add_user(s, args.email, args.name, password, args.role)
                print(f"added {user.email} ({user.role}); they can sign in at /admin on the site's address")
            return
        with tenant_session(sessions, ctx) as s:
            if args.cmd == "list":
                for u in s.scalars(select(PanelUser).order_by(PanelUser.email)):
                    print(f"{u.email}\t{u.name}\t{u.role}\t{'active' if u.active else 'off'}")
                return
            user = s.scalars(select(PanelUser).where(PanelUser.email == auth.normalize_email(args.email))).first()
            if user is None:
                raise SystemExit(f"no one with the email {args.email}")
            if args.cmd == "password":
                auth.set_password(s, user.id, _read_secret("the new password"))
            else:
                auth.set_active(s, user.id, args.cmd == "enable")
            print(f"{user.email}: {args.cmd} done")
    except auth.AuthError as e:
        raise SystemExit(str(e)) from e


def _publishing_command(args) -> None:
    from sqlalchemy import select

    from newspilot import directus
    from newspilot.db import Author
    from newspilot.secret_store import SecretValue

    sessions = _sessions()
    ctx = _context(sessions, args.slug)
    try:
        if args.group == "directus" and args.cmd == "setup":
            print("An admin token is needed once, to add collections and fields. It is not stored.")
            token = SecretValue(_read_secret("a Directus admin token"))
            steps = directus.setup(sessions, ctx, token, apply=args.apply)
            for step in steps:
                print(("  done: " if args.apply else "  would ") + step)
            if not steps:
                print("the layout is complete; nothing to add")
            elif not args.apply:
                print("run again with --apply to make these changes")
        elif args.group == "directus" and args.cmd == "user":
            from newspilot import quickstart

            with tenant_session(sessions, ctx) as s:
                url = settings.get(s, directus.URL_SETTING)
            if not url:
                raise SystemExit(f"set {directus.URL_SETTING} first")
            email = _ask("A Directus admin's email", args.admin_email, os.environ.get("DIRECTUS_ADMIN_EMAIL"))
            password = SecretValue(_ask_secret("That Directus admin's password", env="DIRECTUS_ADMIN_PASSWORD"))
            admin = directus.DirectusClient(url, directus.login(url, email, password))
            token = directus.engine_user(admin, quickstart.engine_email(args.slug))
            with tenant_session(sessions, ctx) as s:
                SecretStore(LocalKeyProvider.from_env()).put(s, directus.ACCESS_KEY_NAME, token.reveal())
            print(f"NewsPilot AI's Directus user is {quickstart.engine_email(args.slug)}, with only the access it "
                  "needs; its new token is stored encrypted (an earlier token no longer works)")  # fmt: skip
        elif args.group == "directus":
            with tenant_session(sessions, ctx) as s:
                cfg = directus.config(s)
            if cfg is None:
                raise SystemExit(f"set {directus.URL_SETTING} and the secret {directus.ACCESS_KEY_NAME} first")
            r = directus.sync(sessions, ctx, directus.DirectusClient(cfg.url, cfg.token))
            print(f"{r.categories} categories, {r.authors} authors")
            for err in r.errors:
                print(f"  {err}")
        elif args.group == "author" and args.cmd == "list":
            with tenant_session(sessions, ctx) as s:
                for a in s.scalars(select(Author).where(Author.active.is_(True)).order_by(Author.name)):
                    marks = [m for m, on in (("default", a.is_default), ("demo: rename it", a.is_demo)) if on]
                    print(f"{a.slug or a.external_id:<24} {a.name}" + (f"  ({', '.join(marks)})" if marks else ""))
        elif args.group == "author":
            with tenant_session(sessions, ctx) as s:
                print(f"default author: {directus.set_default_author(s, args.author).name}")
        else:
            with tenant_session(sessions, ctx) as s:
                author = None if args.author.lower() == "none" else args.author
                cat = directus.set_category_author(s, args.category, author)
                print(f"{cat.name}: " + (author or "the site's default author"))
    except (directus.DirectusError, LookupError) as e:
        raise SystemExit(str(e)) from e


def _worker_command(args) -> None:
    import logging
    import signal
    import threading

    from newspilot import worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sessions = _sessions()
    if args.cmd == "once":
        if args.slug:
            tenant_id = tenant_id_for_slug(sessions, args.slug)
            if tenant_id is None:
                raise SystemExit(f"no tenant with slug {args.slug!r}")
            runs = [worker.run_site(sessions, tenant_id, worker.Deps().resolved())]
        else:
            runs = worker.run_once(sessions)
        for r in runs:
            if not r.claimed:
                print(f"{r.tenant_id}: another worker is on this site right now")
                continue
            print(f"{r.tenant_id}: " + (", ".join(f"{k} {v}" for k, v in sorted(r.done.items())) or "nothing to do"))
            for err in r.errors:
                print(f"  error: {err}")
        return
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    print(f"worker started ({worker.worker_id()}); a pass every {args.tick:g} seconds. Stop with Ctrl+C.")
    worker.run_forever(sessions, tick_seconds=args.tick, stop=stop)
    print("worker stopped")


def _research_command(args) -> None:
    from newspilot import research
    from newspilot.db import Lead
    from newspilot.fetch import Fetcher
    from newspilot.search import ExaSearch

    sessions = _sessions()
    ctx = _context(sessions, args.slug)
    if args.cmd == "run":
        try:
            result = research.run_for_lead(sessions, ctx, args.lead_id, fetcher=Fetcher(), search=ExaSearch())
        except research.ResearchError as e:
            raise SystemExit(str(e)) from e
        print(f"{result.status}: {result.note}")
    with tenant_session(sessions, ctx) as s:
        lead = s.get(Lead, args.lead_id)
        if lead is None:
            raise SystemExit("no such lead")
        if args.cmd == "show":
            print(f"{lead.research_status or 'not researched'}: {lead.research_note or ''}")
        for src in research.pack(s, args.lead_id):
            how = "citation only" if src.link_only else f"{src.words} words via {src.fetched_via}"
            print(f"  {src.role}\t{src.outlet_name or src.outlet}\t{how}\t{src.url}")


def _ideas_command(args) -> None:
    sessions = _sessions()
    ctx = _context(sessions, args.slug)
    if args.group == "score":
        from newspilot.llm.client import LLMClient

        r = scoring.run(sessions, ctx, LLMClient())
        skipped = ", ".join(f"{k} {v}" for k, v in sorted(r.skipped.items())) or "none"
        print(
            f"scored {r.scored}, shortlisted {r.shortlisted}, skipped: {skipped}, expired {r.expired}, "
            f"left for the next run {r.unscored}"
        )
        for err in r.errors:
            print(f"  model error: {err}")
        return
    with tenant_session(sessions, ctx) as s:
        if args.group == "lead":
            from sqlalchemy import select

            from newspilot.db import Lead

            rows = (
                leads.waiting_for_editor(s)
                if args.status == "shortlisted"
                else list(
                    s.scalars(
                        select(Lead)
                        .where(Lead.status == args.status)
                        .order_by(Lead.score.desc().nulls_last())
                        .limit(50)
                    )
                )
            )
            for row in rows:
                score = "-" if row.score is None else f"{row.score:g}"
                print(f"{row.id}\t{score}\t{row.title[:80]}\t{row.score_reason or ''}")
        elif args.cmd == "set":
            cat = categories.upsert(s, slug=args.category, name=args.name, description=args.description)
            print(f"{cat.slug}: {cat.name}")
        elif args.cmd == "list":
            for cat in categories.all_active(s):
                mode = cat.publish_mode or "follows the site"
                print(f"{cat.slug}\t{cat.name}\t{mode}\t{cat.description or ''}")
        elif args.cmd == "mode":
            cat = categories.by_slug(s, args.category)
            if cat is None:
                raise SystemExit(f"no category {args.category!r}")
            publish_mode.set_category_mode(s, cat.id, None if args.mode == "site" else args.mode)
            print(f"{cat.slug}: {args.mode}")


def _sources_command(args) -> None:
    sessions = _sessions()
    ctx = _context(sessions, args.slug)
    if args.group == "scout":
        for r in scout.run_all(sessions, ctx):
            skipped = ", ".join(f"{k} {v}" for k, v in sorted(r.skipped.items())) or "none"
            print(
                f"{r.source_id}\t{r.status}\tnew leads {r.new_leads}\tskipped: {skipped}"
                + (f"\t{r.error}" if r.error else "")
            )
        return
    with tenant_session(sessions, ctx) as s:
        if args.group == "source" and args.cmd == "add":
            try:
                src = sources.add(s, args.url, args.name)
            except ValueError as e:
                raise SystemExit(str(e)) from e
            print(f"watching {src.url} ({src.id})")
        elif args.group == "source" and args.cmd == "list":
            for src in sources.all_sources(s):
                state = "on" if src.enabled else "off"
                last = f"{src.last_status or 'never fetched'}"
                if src.consecutive_failures:
                    last += f" ({src.consecutive_failures} failures in a row)"
                print(f"{src.id}\t{state}\t{src.url}\t{last}")
        elif args.group == "source" and args.cmd in ("enable", "disable"):
            try:
                sources.set_enabled(s, args.source_id, args.cmd == "enable")
            except LookupError as e:
                raise SystemExit(str(e)) from e
            print(f"source {args.cmd}d")
        elif args.group == "source" and args.cmd == "remove":
            print("removed" if sources.remove(s, args.source_id) else "no such source")
        elif args.group == "outlet" and args.cmd == "set":
            try:
                rule = sources.set_rule(s, args.domain, args.rule, args.note)
            except ValueError as e:
                raise SystemExit(str(e)) from e
            print(f"{rule.domain}: {rule.rule}")
        elif args.group == "outlet" and args.cmd == "press":
            rule = sources.set_press_images(s, args.domain, args.state == "on")
            print(f"{rule.domain}: press images {'allowed' if rule.press_images else 'not used'}")
        elif args.group == "outlet" and args.cmd == "list":
            for rule in sources.all_rules(s):
                press = "press images" if rule.press_images else ""
                print(f"{rule.domain}\t{rule.rule}\t{press}\t{rule.note or ''}")
        elif args.group == "outlet" and args.cmd == "remove":
            print("removed" if sources.remove_rule(s, args.domain) else "no rule for that domain")


def _show(value) -> str:
    if value is None or value == {}:
        return "not set (no limit)"
    if value == "":
        return "not set"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items())
    return str(value)


def render_settings(views) -> str:
    wrap = textwrap.TextWrapper(width=100, initial_indent="    ", subsequent_indent="    ")
    out = []
    groups = {}
    for v in views:
        groups.setdefault(v.definition.group, []).append(v)
    for group, items in groups.items():
        title, intro = settings_registry.GROUPS.get(group, (group, ""))
        out += [title.upper(), ""]
        out += [wrap.fill(p) + "\n" for p in intro.split("\n\n") if p]
        for v in items:
            tags = [
                t
                for t in (
                    v.definition.level == "advanced" and "advanced",
                    v.definition.scope == "operator" and "operator",
                )
                if t
            ]
            suffix = f"  ({', '.join(tags)})" if tags else ""
            out.append(f"  {v.definition.label}  [{v.definition.key}]{suffix}")
            out.append(f"    current: {_show(v.value)}")
            out.append(wrap.fill(v.definition.help))
            out.append("")
    return "\n".join(out).rstrip() + "\n"


if __name__ == "__main__":
    sys.exit(main())
