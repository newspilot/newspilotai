# SPDX-License-Identifier: AGPL-3.0-only
"""The newsletter: nobody gets one without confirming, everyone can leave in one click, each newsletter goes out
once, and it lists only what the website shows."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import re
import smtplib
import uuid

import pytest
from sqlalchemy import func, select
from starlette.testclient import TestClient

from newspilot import directus, newsletter, settings
from newspilot.db import NewsletterIssue, NewsletterSubscriber, Tenant
from newspilot.secret_store import SecretStore
from newspilot.tenancy import TenantContext, tenant_session
from newspilot.web import create_app
from tests import test_admin
from tests.test_admin import ADMIN_PW, EDITOR_PW, HOST
from tests.test_website import ARTICLES, NOW, FakeCMS, story

panel = test_admin.panel  # shared fixture
DOMAIN = "news.example.org"


class FakeMailer:
    def __init__(self, fail_after: int | None = None):
        self.sent, self.fail_after = [], fail_after

    @contextlib.contextmanager
    def connect(self, cfg):
        def send(msg):
            if self.fail_after is not None and len(self.sent) >= self.fail_after:
                raise smtplib.SMTPServerDisconnected("connection lost")
            self.sent.append(msg)

        yield send

    def to(self, email):
        return [m for m in self.sent if m["To"] == email]


def _text(msg) -> str:
    return msg.get_body(("plain",)).get_content()


def _link(msg, kind) -> str:
    return re.search(rf"https://{re.escape(DOMAIN)}(/newsletter/{kind}\?t=[\w.]+)", _text(msg)).group(1)


def _setup(sessions, ctx, store, domain, **extra):
    with tenant_session(sessions, ctx) as s:
        s.get(Tenant, ctx.tenant_id).domain = domain
        settings.put(s, directus.URL_SETTING, "https://cms.example.org")
        store.put(s, directus.ACCESS_KEY_NAME, "directus-access-value")
        for key, value in {"smtp.host": "smtp.example.net", "smtp.from_address": "news@example.org",
                           "smtp.username": "news", "newsletter.enabled": True, "newsletter.frequency": "daily",
                           "newsletter.time": "00:00", **extra}.items():  # fmt: skip
            settings.put(s, key, value)
        store.put(s, newsletter.SMTP_KEY_NAME, "smtp-pass-value")


@pytest.fixture
def mail(sessions, two_tenants, keys):
    store, mailer = SecretStore(keys), FakeMailer()
    ctx = dataclasses.replace(two_tenants[0], actor="cli:owner")
    _setup(sessions, ctx, store, DOMAIN)
    cms = FakeCMS(ARTICLES)
    client = TestClient(create_app(sessions, store=store, cms_factory=lambda url, token: cms, mailer=mailer),
                        base_url=f"https://{DOMAIN}")  # fmt: skip

    def run(now=None, m=None):
        return newsletter.run(sessions, ctx, mailer=m or mailer, client_factory=lambda u, t: cms, store=store, now=now)

    def post(path, data=None, **kw):
        return client.post(path, data=data or {}, headers={"host": DOMAIN, **kw.pop("headers", {})}, **kw)

    def get(path):
        return client.get(path, headers={"host": DOMAIN})

    yield dataclasses.make_dataclass("Mail", ["ctx", "store", "mailer", "cms", "run", "post", "get"])(
        ctx, store, mailer, cms, run, post, get
    )
    for t in two_tenants:
        with tenant_session(sessions, t) as s:
            s.get(Tenant, t.tenant_id).domain = None


def _status(sessions, ctx, email):
    with tenant_session(sessions, ctx) as s:
        return s.scalar(select(NewsletterSubscriber.status).where(NewsletterSubscriber.email == email))


@pytest.mark.usefixtures("database")
def test_readers_confirm_first_and_every_newsletter_has_one_click_unsubscribe(sessions, mail):
    home = mail.get("/")
    assert 'action="/newsletter"' in home.text and 'name="website"' in home.text  # the form, with its bot trap
    page = mail.post("/newsletter", {"email": "  Reader@Example.COM "})
    assert page.status_code == 200 and "Check your inbox" in page.text and "no-store" in page.headers["cache-control"]
    assert _status(sessions, mail.ctx, "reader@example.com") == "pending"

    earlier = NOW - dt.timedelta(days=2)  # these passes run on an earlier day, so today's newsletter is still to come
    mail.run(now=earlier)
    (confirm_mail,) = mail.mailer.to("reader@example.com")
    assert "Confirm" in confirm_mail["Subject"]
    mail.run(now=earlier)
    assert len(mail.mailer.sent) == 1  # no newsletter before confirming, and no second confirmation

    link = _link(confirm_mail, "confirm")
    assert "Confirm your subscription" in mail.get(link).text  # opening the link (or a mail scanner) changes nothing
    assert _status(sessions, mail.ctx, "reader@example.com") == "pending"
    tampered = link[:-1] + ("1" if link[-1] == "0" else "0")  # always a different last character
    assert mail.post(tampered).status_code == 400
    assert "You are subscribed" in mail.post(link).text
    assert _status(sessions, mail.ctx, "reader@example.com") == "confirmed"

    mail.run()
    (digest,) = mail.mailer.to("reader@example.com")[1:]
    body = _text(digest)
    assert "Story 1" in body and "Story 2" in body and newsletter.AUTO_LABEL in body  # story 2 was auto-published
    for hidden in ("Secret draft", "Scheduled story", "Merged story", "Older story"):
        assert hidden not in body  # drafts, scheduled, redirected and older than the period: not sent
    assert digest["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    unsubscribe = digest["List-Unsubscribe"].strip("<>").replace(f"https://{DOMAIN}", "")
    assert unsubscribe in body

    mail.run()
    assert len(mail.mailer.to("reader@example.com")) == 2  # each newsletter goes out once

    # One click from the mail app (RFC 8058) unsubscribes, even with the newsletter turned off.
    with tenant_session(sessions, mail.ctx) as s:
        settings.put(s, "newsletter.enabled", False)
    assert mail.post(unsubscribe, content="List-Unsubscribe=One-Click",
                     headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 200  # fmt: skip
    assert _status(sessions, mail.ctx, "reader@example.com") == "unsubscribed"


@pytest.mark.usefixtures("database")
def test_old_or_foreign_links_do_not_work(sessions, mail, two_tenants, keys):
    mail.post("/newsletter", {"email": "reader@example.com"})
    with tenant_session(sessions, mail.ctx) as s:
        sid = s.scalar(select(NewsletterSubscriber.id))
        key = newsletter._key(s, mail.store)
    old = int((NOW - dt.timedelta(days=newsletter.CONFIRM_DAYS + 1)).timestamp())
    assert mail.post(f"/newsletter/confirm?t={newsletter.make_token(key, 'confirm', sid, old)}").status_code == 400
    assert mail.post(f"/newsletter/confirm?t={newsletter.make_token(key, 'unsubscribe', sid)}").status_code == 400
    # The same subscriber's link signed with another site's key does nothing.
    other = dataclasses.replace(two_tenants[1], actor="cli:owner")
    with tenant_session(sessions, other) as s:
        other_key = newsletter._key(s, mail.store)
    assert mail.post(f"/newsletter/confirm?t={newsletter.make_token(other_key, 'confirm', sid, old + 10**6)}"
                     ).status_code == 400  # fmt: skip
    assert _status(sessions, mail.ctx, "reader@example.com") == "pending"


@pytest.mark.usefixtures("database")
def test_the_sign_up_form_resists_abuse(sessions, mail):
    assert mail.post("/newsletter", {"email": "a@example.com", "website": "spam"}).status_code == 400
    assert mail.post("/newsletter", {"email": "b@example.com"}, headers={"origin": "https://evil.example"}
                     ).status_code == 400  # fmt: skip
    assert mail.post("/newsletter", {"email": "not an email"}).status_code == 400
    with tenant_session(sessions, mail.ctx) as s:
        assert s.scalar(select(func.count()).select_from(NewsletterSubscriber)) == 0
    # Signing up twice says the same and sends one confirmation; a confirmed reader gets none.
    for _ in range(2):
        assert "Check your inbox" in mail.post("/newsletter", {"email": "c@example.com"}).text
    mail.run()
    assert len(mail.mailer.to("c@example.com")) == 1
    statuses = [mail.post("/newsletter", {"email": f"r{n}@example.com"}).status_code for n in range(4)]
    assert statuses[-1] == 429  # too many sign-ups from one address in ten minutes


@pytest.mark.usefixtures("database")
def test_a_send_that_stops_carries_on_without_duplicates(sessions, mail):
    with tenant_session(sessions, mail.ctx) as s:
        for n in range(3):
            s.add(NewsletterSubscriber(tenant_id=mail.ctx.tenant_id, email=f"r{n}@example.com", status="confirmed",
                                       confirmed_at=func.now()))  # fmt: skip
    flaky = FakeMailer(fail_after=2)
    result = mail.run(m=flaky)
    assert result.sent == 2 and result.errors
    with tenant_session(sessions, mail.ctx) as s:
        assert s.scalar(select(NewsletterIssue.status)) == "sending"
    mail.run()
    assert sorted(m["To"] for m in flaky.sent + mail.mailer.sent) == [f"r{n}@example.com" for n in range(3)]
    with tenant_session(sessions, mail.ctx) as s:
        issue = s.scalar(select(NewsletterIssue))
        assert (issue.status, issue.sent_count) == ("sent", 3)


@pytest.mark.usefixtures("database")
def test_nothing_new_means_no_newsletter(sessions, mail):
    with tenant_session(sessions, mail.ctx) as s:
        s.add(NewsletterSubscriber(tenant_id=mail.ctx.tenant_id, email="r@example.com", status="confirmed",
                                   confirmed_at=func.now()))  # fmt: skip
    mail.cms.articles = [story(1, published_at=(NOW - dt.timedelta(days=3)).isoformat())]
    mail.run()
    assert not mail.mailer.sent
    with tenant_session(sessions, mail.ctx) as s:
        assert s.scalar(select(NewsletterIssue.note)) == "no new articles"


def test_the_schedule_follows_the_sites_clock():
    from zoneinfo import ZoneInfo

    kolkata = ZoneInfo("Asia/Kolkata")
    plan = newsletter.Plan("weekly", "monday", 8, kolkata)
    monday = dt.datetime(2026, 11, 30, 8, 5, tzinfo=kolkata)  # a Monday
    assert plan.due(monday) == ("2026-W49", dt.datetime(2026, 11, 30, 8, tzinfo=kolkata))
    assert plan.due(monday - dt.timedelta(minutes=10)) is None  # 07:55
    assert plan.due(monday + dt.timedelta(days=1)) is None  # Tuesday
    assert plan.due(dt.datetime(2026, 11, 30, 2, 40, tzinfo=dt.UTC)) is not None  # 08:10 in Kolkata
    daily = newsletter.Plan("daily", "monday", 8, kolkata)
    assert daily.due(dt.datetime(2026, 12, 2, 9, tzinfo=kolkata))[0] == "2026-12-02"


@pytest.mark.usefixtures("database")
def test_an_editor_can_skip_the_next_newsletter(sessions, mail):
    with tenant_session(sessions, mail.ctx) as s:
        s.add(NewsletterSubscriber(tenant_id=mail.ctx.tenant_id, email="r@example.com", status="confirmed",
                                   confirmed_at=func.now()))  # fmt: skip
    with tenant_session(sessions, dataclasses.replace(mail.ctx, actor="user:panel:x")) as s:
        newsletter.skip(s, *newsletter.next_send(s))
    mail.run()
    assert not mail.mailer.sent


def test_email_goes_only_to_public_servers_unless_allowed(monkeypatch):
    cfg = newsletter.SmtpConfig("smtp.internal", 587, "starttls", None, None, "a@example.org", "Site")
    with pytest.raises(newsletter.NewsletterError, match="not a public address"):
        newsletter.SmtpMailer(resolver=lambda h, p: ["10.0.0.5"])._check(cfg)
    newsletter.SmtpMailer(resolver=lambda h, p: ["93.184.216.34"])._check(cfg)
    monkeypatch.setenv(newsletter.ALLOW_PRIVATE_ENV, "1")
    newsletter.SmtpMailer(resolver=lambda h, p: ["10.0.0.5"])._check(cfg)


def test_unencrypted_email_needs_the_operators_permission(monkeypatch):
    cfg = newsletter.SmtpConfig("mailpit", 1025, "plain", None, None, "a@example.org", "Site")
    monkeypatch.delenv(newsletter.ALLOW_PRIVATE_ENV, raising=False)
    mailer = newsletter.SmtpMailer(resolver=lambda h, p: ["10.0.0.5"])
    with pytest.raises(newsletter.NewsletterError, match="only for a local test server"), mailer.connect(cfg):
        pass


def test_every_security_choice_can_be_saved():
    from newspilot import settings_registry

    d = settings_registry.REGISTRY["smtp.security"]
    assert [d.coerce(value) for value, _ in d.choices] == [value for value, _ in d.choices]


def test_headers_cannot_be_injected():
    cfg = newsletter.SmtpConfig("smtp.example.net", 587, "starttls", None, None, "a@example.org", "Site")
    msg = newsletter.message(cfg, "r@example.com", "Hello\r\nBcc: everyone@example.com", "text")
    assert msg["Subject"] == "Hello Bcc: everyone@example.com" and msg["Bcc"] is None


@pytest.mark.usefixtures("database")
def test_admins_run_the_newsletter_in_the_panel(panel, sessions):
    _setup(sessions, dataclasses.replace(panel.ctx, actor="cli:owner"), panel.store, HOST)
    with tenant_session(sessions, panel.ctx) as s:
        s.add(NewsletterSubscriber(tenant_id=panel.ctx.tenant_id, email="=cmd@example.com", status="confirmed",
                                   confirmed_at=func.now()))  # fmt: skip
    panel.login("ed@example.org", EDITOR_PW)
    assert panel.client.get("/admin/newsletter", headers={"host": HOST}).status_code == 403
    panel.login("ada@example.org", ADMIN_PW)
    page = panel.client.get("/admin/newsletter", headers={"host": HOST})
    assert page.status_code == 200 and "Skip this one" in page.text and "=cmd@example.com" in page.text
    csv = panel.client.get("/admin/newsletter/subscribers.csv", headers={"host": HOST})
    assert csv.headers["content-type"].startswith("text/csv") and "'=cmd@example.com" in csv.text
    period = re.search(r'name="period" value="([^"]+)"', page.text).group(1)
    panel.post(
        "/admin/newsletter",
        {"action": "skip", "period": period},
    )
    with tenant_session(sessions, panel.ctx) as s:
        issue = s.scalar(select(NewsletterIssue))
        assert (issue.period, issue.status, issue.decided_by.startswith("user:panel:")) == (period, "skipped", True)
    connections = panel.client.get("/admin/connections", headers={"host": HOST}).text
    assert 'name="smtp.host"' in connections and "smtp-pass-value" not in connections


@pytest.mark.usefixtures("database")
def test_subscribers_stay_with_their_site(sessions, mail, two_tenants):
    mail.post("/newsletter", {"email": "reader@example.com"})
    other = TenantContext(two_tenants[1].tenant_id, actor="cli:owner")
    with tenant_session(sessions, other) as s:
        assert s.scalar(select(func.count()).select_from(NewsletterSubscriber)) == 0
        assert s.get(NewsletterSubscriber, uuid.uuid4()) is None
