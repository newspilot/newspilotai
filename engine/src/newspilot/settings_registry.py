# SPDX-License-Identifier: AGPL-3.0-only
"""Definitions of the settings a site owner can change: type, default, label and help text.

The dashboard (and `newspilot setting list`) shows these to the site owner. Values are stored per tenant in
tenant_settings (see newspilot.settings). The engine itself imposes no publishing or spending limits. Where a limit
makes sense, it is a setting here, off by default, with help text so the owner can make an informed choice.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from newspilot.llm.stages import MODEL_ID, STAGES

KINDS = ("int", "bool", "text", "choice", "timezone", "int_map", "model")
# site: the site owner sees and changes it. operator: whoever runs the installation (on a self-hosted install that is
# the site owner too; on the hosted service it is NewsPilot AI, and customers do not see it).
SCOPES = ("site", "operator")
# basic: on the main settings page. advanced: behind "More options".
LEVELS = ("basic", "advanced")
# At most this many basic site settings. See docs/settings.md before raising it.
SITE_BASIC_BUDGET = 12
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")


class InvalidSettingError(ValueError):
    """A value does not fit its setting's definition."""


@dataclass(frozen=True)
class SettingDef:
    key: str
    kind: str
    default: Any
    label: str
    help: str
    group: str
    minimum: int | None = None
    maximum: int | None = None
    scope: str = "site"
    level: str = "basic"
    # Shown in the admin panel. A few settings are left out on purpose (the site owner chose a short panel); they keep
    # their defaults and can still be changed with `newspilot setting set`.
    panel: bool = True
    # For choice settings: (value, label) pairs.
    choices: tuple[tuple[str, str], ...] = ()
    # For text settings: a regular expression the whole value must match, and how to describe it in an error.
    pattern: str | None = None
    pattern_hint: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KINDS or self.scope not in SCOPES or self.level not in LEVELS:
            raise ValueError(f"{self.key}: invalid kind, scope or level")

    def coerce(self, value: Any) -> Any:
        """Validate a value (also accepts strings, as typed on the command line). None means "not set"."""
        if value is None or (isinstance(value, str) and value.strip().lower() in ("", "none", "off", "unlimited")):
            return None
        if self.kind == "int":
            return self._int(value)
        if self.kind == "bool":
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no"):
                return False
            raise InvalidSettingError(f"{self.key}: expected yes or no, got {value!r}")
        if self.kind == "timezone":
            text = str(value).strip()
            try:
                ZoneInfo(text)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise InvalidSettingError(
                    f"{self.key}: {text!r} is not a time zone; use a name such as Asia/Kolkata"
                ) from e
            return text
        if self.kind == "choice":
            text = str(value).strip()
            if text not in {v for v, _ in self.choices}:
                raise InvalidSettingError(f"{self.key}: choose one of {', '.join(v for v, _ in self.choices)}")
            return text
        if self.kind == "text":
            text = str(value).strip()
            if self.pattern and not re.fullmatch(self.pattern, text):
                raise InvalidSettingError(f"{self.key}: {self.pattern_hint or 'invalid value'}")
            if self.maximum is not None and len(text) > self.maximum:
                raise InvalidSettingError(f"{self.key}: at most {self.maximum} characters")
            return text
        if self.kind == "int_map":
            if isinstance(value, str):
                value = _parse_map(self.key, value)
            if not isinstance(value, dict):
                raise InvalidSettingError(f"{self.key}: expected category=number pairs")
            out = {}
            for slug, n in value.items():
                if not isinstance(slug, str) or not _SLUG.match(slug):
                    raise InvalidSettingError(f"{self.key}: {slug!r} is not a category slug")
                out[slug] = self._int(n)
            return out
        if self.kind == "model":
            return self._model(value)
        raise InvalidSettingError(f"{self.key}: unknown kind {self.kind!r}")

    def _model(self, value: Any) -> dict[str, Any]:
        """A model route: "vendor/model", or {"model": ..., "temperature": 0-2, "max_tokens": n} (JSON on the CLI)."""
        if isinstance(value, str):
            text = value.strip()
            try:
                value = json.loads(text) if text.startswith("{") else {"model": text}
            except ValueError as e:
                raise InvalidSettingError(f"{self.key}: not valid JSON") from e
        if not isinstance(value, dict):
            raise InvalidSettingError(f"{self.key}: expected a model ID or a JSON object")
        unknown = set(value) - {"model", "temperature", "max_tokens"}
        if unknown:
            raise InvalidSettingError(f"{self.key}: unknown fields {sorted(unknown)}")
        model = value.get("model")
        if not isinstance(model, str) or not MODEL_ID.match(model):
            raise InvalidSettingError(f"{self.key}: model must look like vendor/model-name, got {model!r}")
        out: dict[str, Any] = {"model": model}
        if value.get("temperature") is not None:
            try:
                temperature = float(value["temperature"])
            except (TypeError, ValueError) as e:
                raise InvalidSettingError(f"{self.key}: temperature must be a number") from e
            if not 0 <= temperature <= 2:
                raise InvalidSettingError(f"{self.key}: temperature must be between 0 and 2")
            out["temperature"] = temperature
        if value.get("max_tokens") is not None:
            out["max_tokens"] = SettingDef(self.key, "int", None, "", "", "", minimum=1, maximum=200_000)._int(
                value["max_tokens"]
            )
        return out

    def _int(self, value: Any) -> int:
        if isinstance(value, bool):
            raise InvalidSettingError(f"{self.key}: expected a whole number")
        try:
            n = int(str(value).strip()) if not isinstance(value, int) else value
        except ValueError as e:
            raise InvalidSettingError(f"{self.key}: expected a whole number, got {value!r}") from e
        if self.minimum is not None and n < self.minimum:
            raise InvalidSettingError(f"{self.key}: must be at least {self.minimum}")
        if self.maximum is not None and n > self.maximum:
            raise InvalidSettingError(f"{self.key}: must be at most {self.maximum}")
        return n


def _parse_map(key: str, text: str) -> dict[str, str]:
    """'results=10, analysis=2' -> {'results': '10', 'analysis': '2'}"""
    out = {}
    for part in filter(None, (p.strip() for p in text.split(","))):
        slug, sep, n = part.partition("=")
        if not sep:
            raise InvalidSettingError(f"{key}: write category=number pairs, separated by commas")
        out[slug.strip()] = n.strip()
    return out


GROUPS: dict[str, tuple[str, str]] = {
    "newsletter": (
        "Newsletter",
        "A digest of your new articles for readers who signed up on your website, sent through your own email "
        "provider. Off until you turn it on.",
    ),
    "site": (
        "Your site",
        "Who the site is for and what it publishes. NewsPilot AI uses this to judge which story ideas fit, and to "
        "write in the right language.",
    ),
    "story_ideas": (
        "Story ideas",
        "New items from your sources are scored for your readers. The best ideas are sent to your editors for "
        "approval, and the rest are skipped with a reason you can see.",
    ),
    "models": (
        "AI models",
        "Which AI model each step of the pipeline uses. On a self-hosted install you choose them here; the values "
        "shown are the defaults. On the hosted service, NewsPilot AI chooses and tests the models, and this group "
        "is not shown. For an honest quality check, the review step should use a different model family from the "
        "drafting step, so a model does not grade its own work.",
    ),
    "scouting": (
        "Scouting",
        "How sources are read for story ideas. The engine handles this on its own; these are tuning knobs for "
        "whoever runs the installation.",
    ),
    "publishing": (
        "Publishing pace",
        "NewsPilot AI applies no publishing limit unless you set one here. Every limit below is off by default.\n\n"
        "Google does not publish a safe number of articles per day. Its spam policies do treat 'scaled content "
        "abuse' as spam: generating many pages mainly to manipulate search rankings, without adding value for "
        "readers. The policy applies whether pages are written by people, by AI or by both, and affected sites "
        "can lose rankings or receive a manual action.\n\n"
        "Fewer articles that each add something new (context, analysis, data, original reporting) are safer than "
        "volume. A sensible approach is to start a new site slowly, and raise a limit only while your pages are "
        "being indexed and there are no manual actions. These limits apply to new articles only. "
        "Corrections and updates to articles already live are never delayed.",
    ),
}

_DEFS = [
    SettingDef(
        key="site.language",
        kind="text",
        default="en",
        group="site",
        label="Language",
        help="The language your site publishes in, as a language code: en, hi, es, pt-BR and so on. Sources can "
        "be in any language; articles are written in this one.",
        pattern=r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*",
        pattern_hint="use a language code such as en, hi, es or pt-BR",
    ),
    SettingDef(
        key="site.audience",
        kind="text",
        default="",
        maximum=600,
        group="site",
        label="What your site covers, and for whom",
        help="One or two sentences, for example 'Local news, sport and events for readers in and around the "
        "city.' Story ideas are scored against this, so be specific about what is in and out of scope.",
    ),
    SettingDef(
        key="site.house_style",
        kind="text",
        default="",
        maximum=2000,
        group="site",
        label="House style (optional)",
        help="How your articles should read, in your own words: tone, spelling, how you write dates, numbers, "
        "money and names, words to avoid. It is added to the writer's instructions. Leave empty for a clear, "
        "neutral news style.",
        level="advanced",
        panel=False,
    ),
    SettingDef(
        key="leads.daily_ideas",
        kind="int",
        default=None,
        minimum=1,
        group="story_ideas",
        label="Story ideas per day sent for approval",
        help="The most story ideas to send to your editors in any 24 hours, best first. Empty means no limit: every "
        "idea that scores well enough is sent. Setting a number keeps the approval queue short.",
        level="advanced",
        panel=False,
    ),
    SettingDef(
        key="publish.daily_limit",
        kind="int",
        default=None,
        minimum=1,
        group="publishing",
        label="New articles per day (whole site)",
        help="The most new articles to publish in any 24 hours across the whole site. Empty means no limit. "
        "When the limit is reached, approved articles wait and go out as soon as it allows.",
    ),
    SettingDef(
        key="publish.category_daily_limits",
        kind="int_map",
        default={},
        minimum=1,
        group="publishing",
        level="advanced",  # also shown per category on the Categories page
        label="New articles per day, by category",
        help="Limits for individual categories, as category=number pairs (for example: results=6, analysis=2). "
        "Categories not listed have no limit of their own. The site-wide limit still applies.",
        panel=False,
    ),
    SettingDef(
        key="publish.source_daily_limit",
        kind="int",
        default=None,
        minimum=1,
        group="publishing",
        level="advanced",
        label="New articles per day from one source outlet",
        help="The most new articles in any 24 hours whose lead came from the same outlet (website). Empty means "
        "no limit. Leaning heavily on one outlet's reporting is the pattern that looks most like republishing.",
        panel=False,
    ),
    SettingDef(
        key="publish.min_gap_minutes",
        kind="int",
        default=None,
        minimum=0,
        maximum=24 * 60,
        group="publishing",
        level="advanced",
        label="Minutes between new articles",
        help="The shortest time between two new articles going live. Empty means no gap. Spacing articles out "
        "avoids bursts of many pages at once.",
    ),
]

_DEFS += [
    SettingDef(
        key="leads.min_score",
        kind="int",
        default=6,
        minimum=0,
        maximum=10,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Minimum score for a story idea (0 to 10)",
        help="Story ideas scoring below this are skipped rather than sent to editors. The score adds up reader "
        "interest (0-3), whether it is real news (0-3) and whether readers would search for it (0-4), minus 3 if "
        "the site covered the same event in the last three days.",
    ),
    SettingDef(
        key="quality.min_score",
        kind="int",
        default=60,
        minimum=0,
        maximum=100,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Lowest quality score that passes (0 to 100)",
        help="The quality check scores each article from 0 to 100 (an AI review against the sources, minus "
        "penalties for problems the code finds). Below this, and with any must-fix problem, the article is held.",
    ),
    SettingDef(
        key="info_gain.min",
        kind="int",
        default=2,
        minimum=0,
        maximum=5,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Lowest information gain that passes (0 to 5)",
        help="How much an article must add beyond the original report it was written from. Below this, or when "
        "most of it restates the original without adding much, it is held, so the site does not republish others' "
        "work in other words.",
    ),
    SettingDef(
        key="quality.max_copy_run",
        kind="int",
        default=25,
        minimum=8,
        maximum=200,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Longest run of words copied from a source",
        help="A paragraph that repeats this many words in a row from one source (outside quotation marks) counts "
        "as copying: it is rewritten, or the article is held.",
    ),
    SettingDef(
        key="quality.max_quote_words",
        kind="int",
        default=30,
        minimum=5,
        maximum=200,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Longest quotation (words)",
        help="Quotations longer than this are shortened, or the article is held. Short quotes, attributed, are "
        "normal reporting; long ones reproduce someone else's work.",
    ),
    SettingDef(
        key="draft.min_words",
        kind="int",
        default=400,
        minimum=100,
        maximum=5000,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Shortest article (words)",
        help="A draft shorter than this gets one more attempt with more context from the sources. If it is still "
        "short, the article is held for an editor rather than padded.",
    ),
    SettingDef(
        key="links.internal",
        kind="bool",
        default=True,
        group="links",
        label="Add links to your own articles",
        help="New articles link to your published articles they mention, and older articles get a link to new ones "
        "that they mention. Only existing words become links; the text is never changed otherwise.",
    ),
    SettingDef(
        key="links.max_internal",
        kind="int",
        default=3,
        minimum=1,
        maximum=10,
        group="links",
        scope="operator",
        level="advanced",
        label="Most links to your own articles, per article",
        help="A few well-chosen links help readers; many look like spam to readers and search engines. 3 is a good "
        "start.",
    ),
    SettingDef(
        key="indexnow.enabled",
        kind="bool",
        default=True,
        group="website",
        label="Tell search engines about new articles (IndexNow)",
        help="When an article is published or changed on your website, Bing, Yandex and other IndexNow search "
        "engines are told at once, so they visit it sooner. Needs your website's domain.",
    ),
    SettingDef(
        key="slack.post_every_minutes",
        kind="int",
        default=None,
        minimum=5,
        maximum=24 * 60,
        group="slack",
        label="Send story ideas to Slack every … minutes",
        help="Empty sends each idea as soon as it is scored. A number sends them together, at most once in that many "
        "minutes, so editors can look at a batch at a time.",
    ),
    SettingDef(
        key="site.timezone",
        kind="timezone",
        default="UTC",
        group="site",
        level="advanced",
        label="Time zone",
        help="Where your site is, as a time zone name such as Asia/Kolkata, Europe/London or America/New_York. Dates "
        "on the website and in this panel are shown in it, and the newsletter is sent by its clock.",
    ),
    SettingDef(
        key="site.about",
        kind="text",
        default="",
        maximum=3000,
        group="site",
        label="About the site: what it is for",
        help="A few sentences for readers: why the site exists, who is behind it and what it promises. Shown on the "
        "website's About page and given to search engines as the publisher's description.",
    ),
    SettingDef(
        key="website.font",
        kind="choice",
        default="mixed",
        group="website",
        label="Font style",
        help="Classic: serif headlines and text, like a newspaper. Modern: clean sans-serif everywhere. Mixed: "
        "sans-serif headlines with serif text, easy to read at length.",
        choices=(("classic", "Classic (serif)"), ("modern", "Modern (sans-serif)"), ("mixed", "Mixed")),
    ),
    SettingDef(
        key="website.logo",
        kind="text",
        default=None,
        group="website",
        label="Logo",
        help="The ID of your logo in Directus (open it in Files: the ID is in the address). Leave empty to show the "
        "site's name in its place.",
        pattern=r"[0-9a-fA-F-]{36}",
        pattern_hint="use the image's ID from Directus Files, for example 4f0c1d2e-...",
    ),
    SettingDef(
        key="website.accent",
        kind="text",
        default="#1a56db",
        group="website",
        label="Accent colour",
        help="The colour of links and highlights, as a hex code such as #1a56db. Text on it is made black or white, "
        "whichever is easier to read.",
        pattern=r"#[0-9a-fA-F]{6}",
        pattern_hint="use a hex colour such as #1a56db",
    ),
    SettingDef(
        key="website.footer",
        kind="text",
        default="",
        maximum=500,
        group="website",
        level="advanced",
        label="Footer text",
        help="A line at the bottom of every page, for example your publisher details or a copyright notice.",
    ),
    SettingDef(
        key="directus.url",
        kind="text",
        default=None,
        maximum=300,
        group="publishing",
        label="Directus address",
        help="Your Directus address, for example https://cms.example.com. Articles are saved there: as drafts for an "
        "editor to publish (human approval), or published straight away where you chose auto-publish. Also store "
        "the secret directus.token. docs/directus.md has the full setup.",
        pattern=r"https?://[^\s/]+(/[^\s]*)?",
        pattern_hint="use the full address, starting with https://",
    ),
    SettingDef(
        key="directus.site",
        kind="text",
        default=None,
        maximum=63,
        group="directus",
        scope="operator",
        level="advanced",
        panel=False,
        label="Site name in a shared Directus",
        help="Only when several sites share one Directus (a hosting service): a short name for this site. Every "
        "item it writes is tagged with it, every read is limited to it, and its files go in a folder of its own. "
        "Leave empty for a Directus of its own, which is the usual case.",
        pattern=r"[a-z0-9][a-z0-9-]{0,62}",
        pattern_hint="use lowercase letters, digits and dashes",
    ),
    SettingDef(
        key="directus.review",
        kind="choice",
        default="directus",
        group="directus",
        scope="operator",
        level="advanced",
        panel=False,
        label="Where editors approve articles",
        help="In Directus (the usual case): drafts go to Directus, and an editor publishing one there is their "
        "approval. Outside Directus: editors approve somewhere else (a hosting service's dashboard), and Directus "
        "receives each article only once it is approved, already published.",
        choices=(("directus", "In Directus"), ("outside", "Outside Directus")),
    ),
    SettingDef(
        key="slack.channel",
        kind="text",
        default=None,
        group="slack",
        label="Slack channel for story ideas",
        help="The ID of the Slack channel where editors approve story ideas, for example C0123ABCDEF (in Slack, open "
        "the channel's details: the ID is at the bottom). Invite the NewsPilot app to the channel. Anyone in it can "
        "approve or reject ideas. Leave empty if you do not use Slack. docs/slack.md has the full setup.",
        pattern=r"[CG][A-Z0-9]{8,20}",
        pattern_hint="use the channel ID (it starts with C, for example C0123ABCDEF), not its name",
    ),
    SettingDef(
        key="schedule.scout_minutes",
        kind="int",
        default=180,
        minimum=10,
        maximum=24 * 60,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Minutes between scouting runs",
        help="How often the worker reads the site's sources for new story ideas. Scoring, research, drafting and "
        "checks run on every pass of the worker, whenever there is something for them to do.",
    ),
    SettingDef(
        key="scout.max_age_hours",
        kind="int",
        default=72,
        minimum=1,
        maximum=24 * 30,
        group="scouting",
        scope="operator",
        level="advanced",
        label="Ignore feed items older than (hours)",
        help="Feed items published longer ago than this are not news any more and are skipped. Some feeds mix "
        "years-old articles in with new ones. Items without a date are judged by any date in their address.",
    ),
]

_DEFS += [
    SettingDef(
        key="newsletter.enabled",
        kind="bool",
        default=False,
        group="newsletter",
        level="advanced",
        label="Send a newsletter",
        help="Email a digest of your newly published articles to readers who signed up on your website. Readers "
        "confirm by email before they get anything (double opt-in), and every newsletter has a one-click "
        "unsubscribe. Needs the email (SMTP) connection and your website's domain.",
    ),
    SettingDef(
        key="newsletter.frequency",
        kind="choice",
        default="weekly",
        group="newsletter",
        level="advanced",
        label="How often",
        help="Daily: the articles published since the last newsletter, every day. Weekly: once a week, on the day "
        "you choose. A newsletter with no new articles is not sent.",
        choices=(("daily", "Daily"), ("weekly", "Weekly")),
    ),
    SettingDef(
        key="newsletter.day",
        kind="choice",
        default="monday",
        group="newsletter",
        level="advanced",
        label="Day (weekly)",
        help="The day a weekly newsletter goes out.",
        choices=tuple(
            (d, d.title()) for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        ),
    ),
    SettingDef(
        key="newsletter.time",
        kind="choice",
        default="08:00",
        group="newsletter",
        level="advanced",
        label="Time",
        help="When it goes out, by your site's time zone (Site & website). It is sent on the worker's first pass "
        "after this time.",
        choices=tuple((f"{h:02d}:00", f"{h:02d}:00") for h in range(24)),
    ),
    SettingDef(
        key="newsletter.max_articles",
        kind="int",
        default=None,
        minimum=1,
        maximum=50,
        group="newsletter",
        level="advanced",
        label="Most articles in one newsletter",
        help="Leave empty to include every new article (at most 50, newest first).",
    ),
    SettingDef(
        key="smtp.host",
        kind="text",
        default=None,
        maximum=253,
        group="newsletter",
        level="advanced",
        label="Email server (SMTP host)",
        help="Your email provider's SMTP server, for example smtp.gmail.com, email-smtp.eu-west-1.amazonaws.com or "
        "smtp-relay.brevo.com. Also store the secret smtp.password.",
        pattern=r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?",
        pattern_hint="use the host name only, for example smtp.example.com",
    ),
    SettingDef(
        key="smtp.port",
        kind="int",
        default=None,
        minimum=1,
        maximum=65535,
        group="newsletter",
        level="advanced",
        label="SMTP port",
        help="Leave empty for the usual port: 587 with STARTTLS, 465 with SSL, 1025 with no encryption (Mailpit).",
    ),
    SettingDef(
        key="smtp.security",
        kind="choice",
        default="starttls",
        group="newsletter",
        level="advanced",
        label="SMTP security",
        help="How the connection is encrypted. Your provider's setup page says which; STARTTLS on port 587 is the "
        'most common. "No encryption" is only for a test mail server on your own machine (such as Mailpit), and works '
        "only when the operator sets NEWSPILOT_ALLOW_PRIVATE_SMTP=1.",
        choices=(
            ("starttls", "STARTTLS (port 587)"),
            ("ssl", "SSL/TLS (port 465)"),
            ("plain", "No encryption: a local test server only"),
        ),
    ),
    SettingDef(
        key="smtp.username",
        kind="text",
        default=None,
        maximum=254,
        group="newsletter",
        level="advanced",
        label="SMTP username",
        help="The username your provider gives for SMTP (often your email address or an API key name).",
    ),
    SettingDef(
        key="smtp.from_address",
        kind="text",
        default=None,
        maximum=254,
        group="newsletter",
        level="advanced",
        label="Send from",
        help="The address newsletters come from, for example news@example.com. Your provider must allow it; set "
        "up SPF and DKIM for its domain so the mail is not marked as spam.",
        pattern=r"[^@\s]+@[^@\s]+\.[^@\s]+",
        pattern_hint="use an email address such as news@example.com",
    ),
]

_DEFS += [
    SettingDef(
        key=f"models.{stage.name}",
        kind="model",
        default=dict(stage.default),
        group="models",
        scope="operator",
        level="advanced",
        label=f"Model: {stage.label}",
        help=stage.purpose,
    )
    for stage in STAGES.values()
]

REGISTRY: dict[str, SettingDef] = {d.key: d for d in _DEFS}


def for_site_owner(*, include_advanced: bool = True) -> list[SettingDef]:
    """The settings a site owner sees (the hosted service shows only these; operator settings stay hidden)."""
    return [d for d in _DEFS if d.scope == "site" and (include_advanced or d.level == "basic")]


def definition(key: str) -> SettingDef | None:
    return REGISTRY.get(key)


def by_group() -> dict[str, list[SettingDef]]:
    out: dict[str, list[SettingDef]] = {}
    for d in _DEFS:
        out.setdefault(d.group, []).append(d)
    return out
