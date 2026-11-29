# SPDX-License-Identifier: AGPL-3.0-only
"""Model routing, the OpenRouter client and usage records. HTTP is faked: no network, no real keys."""

from __future__ import annotations

import dataclasses
import json
import sys
import textwrap

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from newspilot import leads, settings, settings_registry, signals, workflow
from newspilot.db import Article, TenantSecret, UsageRecord
from newspilot.llm import routing, usage
from newspilot.llm.client import EmptyReplyError, LLMClient, LLMError, ProviderError
from newspilot.llm.keys import KeyResolver, MissingKeyError
from newspilot.llm.routing import ModelChoice, ModelRoute, SettingsModelRouter
from newspilot.secret_store import SecretStore
from newspilot.settings_registry import InvalidSettingError
from newspilot.tenancy import tenant_session

PLATFORM_KEY = "platform-test-key-" + "p" * 20
SITE_KEY = "site-test-key-" + "s" * 20
MESSAGES = [{"role": "user", "content": "Write the story."}]


def ok_body(text="An article.", *, cost=0.0123, finish="stop", model="openai/gpt-6-luna-pro"):
    return {
        "id": "gen-123",
        "model": model,
        "choices": [{"message": {"content": text}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 800, "cost": cost},
    }


class FakeProvider:
    """Replies from a script of (status, body) pairs and remembers every request."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.responses.pop(0)
        if isinstance(body, Exception):
            raise body
        return httpx.Response(status, json=body)


def client(provider, keys, *, router=None, sleeps=None):
    return LLMClient(
        http=httpx.Client(transport=httpx.MockTransport(provider)),
        keys=keys,
        router=router or SettingsModelRouter(),
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
    )


@pytest.fixture
def ctx(two_tenants):
    return dataclasses.replace(two_tenants[0], actor="system:pipeline")


@pytest.fixture
def platform_keys(keys):
    return KeyResolver(store=SecretStore(keys), env={"NEWSPILOT_OPENROUTER_API_KEY": PLATFORM_KEY})


def _records(sessions, ctx):
    with tenant_session(sessions, ctx) as s:
        return list(s.scalars(select(UsageRecord).order_by(UsageRecord.id)))


# ── settings (no database) ──────────────────────────────────────────────────────────────────────────────────────


def test_model_settings_are_operator_only():
    for stage in ("draft", "rewrite", "review", "seo", "image_check", "image"):
        d = settings_registry.definition(f"models.{stage}")
        assert d.scope == "operator" and d.kind == "model" and d.default["model"]
    assert not any(d.key.startswith("models.") for d in settings_registry.for_site_owner())


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-model",
        '{"model": "a/b", "temperature": 3}',
        '{"model": "a/b", "top_k": 5}',
        '{"model": "a/b", "max_tokens": 0}',
        "{broken",
    ],
)
def test_bad_model_values_are_refused(bad):
    with pytest.raises(InvalidSettingError):
        settings_registry.definition("models.draft").coerce(bad)


def test_image_stage_is_not_a_chat_call(keys):
    with pytest.raises(LLMError, match="image"):
        LLMClient(keys=KeyResolver(env={}), router=SettingsModelRouter()).complete(None, "image", MESSAGES)


# ── routing ─────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_defaults_then_settings_override(sessions, ctx):
    router = SettingsModelRouter()
    with tenant_session(sessions, ctx) as s:
        default = router.choose(s, "draft")
        assert default.source == "default" and default.route.model == "openai/gpt-6-luna-pro"
        assert default.route.temperature == 0.6
        settings.put(s, "models.draft", "anthropic/claude-sonnet-5.5")
        chosen = router.choose(s, "draft")
    assert chosen.source == "settings" and chosen.route.model == "anthropic/claude-sonnet-5.5"
    assert chosen.route.temperature == 0.6 and chosen.route.max_tokens == 8000  # merged over the default
    with tenant_session(sessions, ctx) as s, pytest.raises(routing.UnknownStageError):
        router.choose(s, "summarise")


@pytest.mark.usefixtures("database")
def test_review_family_warning(sessions, ctx):
    with tenant_session(sessions, ctx) as s:
        assert routing.route_warnings(s, SettingsModelRouter()) == []
        settings.put(s, "models.review", "openai/gpt-6-luna")
        warnings = routing.route_warnings(s, SettingsModelRouter())
    assert len(warnings) == 1 and "same model family" in warnings[0]


def test_custom_router_from_environment(tmp_path, monkeypatch):
    (tmp_path / "my_platform_router.py").write_text(
        textwrap.dedent("""
        from newspilot.llm.routing import ModelChoice, ModelRoute

        class PlatformRouter:
            name = "platform"
            def choose(self, session, stage, *, article_id=None, lead_id=None):
                return ModelChoice(stage, ModelRoute("vendor/tested-model"), variant="exp-1-b", source="platform")

        router = PlatformRouter()  # an instance works too
    """)
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("NEWSPILOT_MODEL_ROUTER", "my_platform_router:PlatformRouter")
    routing.set_router(None)
    try:
        choice = routing.get_router().choose(None, "draft")  # never reads the site's settings
        assert (choice.route.model, choice.variant, choice.source) == ("vendor/tested-model", "exp-1-b", "platform")
        monkeypatch.setenv("NEWSPILOT_MODEL_ROUTER", "my_platform_router:router")
        routing.set_router(None)
        assert routing.get_router().choose(None, "seo").variant == "exp-1-b"
    finally:
        routing.set_router(None)
        sys.modules.pop("my_platform_router", None)
    monkeypatch.setenv("NEWSPILOT_MODEL_ROUTER", "no-colon")
    with pytest.raises(ValueError):
        routing.get_router()
    routing.set_router(None)


# ── client and usage records ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_successful_call_is_recorded(sessions, ctx, platform_keys):
    provider = FakeProvider((200, ok_body()))
    with tenant_session(sessions, ctx) as s:
        reply = client(provider, platform_keys).complete(s, "draft", MESSAGES)
    assert reply.text == "An article." and reply.key_source == "platform" and reply.cost_usd is not None
    sent = provider.requests[0]
    assert sent.headers["Authorization"] == f"Bearer {PLATFORM_KEY}"
    body = json.loads(sent.content)
    assert (
        body["model"] == "openai/gpt-6-luna-pro" and body["max_tokens"] == 8000 and body["usage"] == {"include": True}
    )
    [rec] = _records(sessions, ctx)
    assert (rec.stage, rec.model, rec.key_source, rec.ok) == ("draft", "openai/gpt-6-luna-pro", "platform", True)
    assert (rec.prompt_tokens, rec.completion_tokens, float(rec.cost_usd)) == (1200, 800, 0.0123)
    assert PLATFORM_KEY not in str([rec.error, rec.request_id, rec.model])


@pytest.mark.usefixtures("database")
def test_site_key_is_preferred(sessions, ctx, keys, platform_keys):
    with tenant_session(sessions, ctx) as s:
        SecretStore(keys).put(s, "openrouter.api_key", SITE_KEY)
    provider = FakeProvider((200, ok_body()))
    with tenant_session(sessions, ctx) as s:
        reply = client(provider, platform_keys).complete(s, "seo", MESSAGES)
    assert reply.key_source == "tenant"
    assert provider.requests[0].headers["Authorization"] == f"Bearer {SITE_KEY}"


@pytest.mark.usefixtures("database")
def test_rejected_site_key_is_marked_and_not_replaced_by_platform_key(sessions, ctx, keys, platform_keys):
    with tenant_session(sessions, ctx) as s:
        SecretStore(keys).put(s, "openrouter.api_key", SITE_KEY)
    provider = FakeProvider((401, {"error": {"message": "invalid key"}}))
    with tenant_session(sessions, ctx) as s, pytest.raises(ProviderError) as exc:
        client(provider, platform_keys).complete(s, "draft", MESSAGES)
    assert exc.value.status == 401 and len(provider.requests) == 1  # not retried
    with tenant_session(sessions, ctx) as s:
        assert s.get(TenantSecret, (ctx.tenant_id, "openrouter.api_key")).status == "invalid"
        with pytest.raises(MissingKeyError, match="rejected"):
            platform_keys.resolve(s, "openrouter")


@pytest.mark.usefixtures("database")
def test_rate_limits_and_server_errors_are_retried(sessions, ctx, platform_keys):
    sleeps = []
    provider = FakeProvider((429, {"error": {"message": "slow down"}}), (503, {}), (200, ok_body()))
    with tenant_session(sessions, ctx) as s:
        reply = client(provider, platform_keys, sleeps=sleeps).complete(s, "draft", MESSAGES)
    assert reply.text and sleeps == [1, 2]
    assert [r.ok for r in _records(sessions, ctx)] == [False, False, True]


@pytest.mark.usefixtures("database")
def test_other_client_errors_are_not_retried(sessions, ctx, platform_keys):
    provider = FakeProvider((400, {"error": {"message": "bad request"}}))
    with tenant_session(sessions, ctx) as s, pytest.raises(ProviderError, match="HTTP 400: bad request"):
        client(provider, platform_keys).complete(s, "draft", MESSAGES)
    assert len(provider.requests) == 1


@pytest.mark.usefixtures("database")
def test_network_errors_give_up_after_three_attempts(sessions, ctx, platform_keys):
    boom = httpx.ConnectError("down")
    provider = FakeProvider((0, boom), (0, boom), (0, boom))
    with tenant_session(sessions, ctx) as s, pytest.raises(ProviderError, match="network error"):
        client(provider, platform_keys).complete(s, "draft", MESSAGES)
    assert len(_records(sessions, ctx)) == 3


@pytest.mark.usefixtures("database")
def test_empty_reply_on_token_limit_is_retried_with_more_tokens(sessions, ctx, platform_keys):
    provider = FakeProvider((200, ok_body("", finish="length")), (200, ok_body("Now complete.")))
    with tenant_session(sessions, ctx) as s:
        settings.put(s, "models.seo", '{"model": "deepseek/deepseek-v4.1-flash-1017", "max_tokens": 3000}')
        reply = client(provider, platform_keys).complete(s, "seo", MESSAGES)
    assert reply.text == "Now complete."
    first, second = (json.loads(r.content)["max_tokens"] for r in provider.requests)
    assert (first, second) == (3000, 8000)
    assert [r.ok for r in _records(sessions, ctx)] == [False, True]  # the empty reply still cost tokens


@pytest.mark.usefixtures("database")
def test_two_empty_replies_raise(sessions, ctx, platform_keys):
    provider = FakeProvider((200, ok_body("")), (200, ok_body("  ")))
    with tenant_session(sessions, ctx) as s, pytest.raises(EmptyReplyError):
        client(provider, platform_keys).complete(s, "draft", MESSAGES)


@pytest.mark.usefixtures("database")
def test_no_key_means_no_call(sessions, ctx):
    provider = FakeProvider()
    with tenant_session(sessions, ctx) as s, pytest.raises(MissingKeyError, match="NEWSPILOT_OPENROUTER_API_KEY"):
        client(provider, KeyResolver(env={})).complete(s, "draft", MESSAGES)
    assert provider.requests == []


@pytest.mark.usefixtures("database")
def test_usage_survives_when_the_callers_work_rolls_back(sessions, ctx, platform_keys):
    provider = FakeProvider((200, ok_body()))
    with pytest.raises(RuntimeError, match="later step failed"), tenant_session(sessions, ctx) as s:
        client(provider, platform_keys).complete(s, "draft", MESSAGES)
        raise RuntimeError("later step failed")
    assert len(_records(sessions, ctx)) == 1


@pytest.mark.usefixtures("database")
def test_custom_router_variant_is_recorded(sessions, ctx, platform_keys):
    class ExperimentRouter:
        def choose(self, session, stage, *, article_id=None, lead_id=None):
            return ModelChoice(stage, ModelRoute("anthropic/claude-sonnet-5.5", 0.5, 6000), "draft-b", "experiment")

    provider = FakeProvider((200, ok_body(model="anthropic/claude-sonnet-5.5")))
    with tenant_session(sessions, ctx) as s:
        client(provider, platform_keys, router=ExperimentRouter()).complete(s, "draft", MESSAGES)
    [rec] = _records(sessions, ctx)
    assert (rec.model, rec.variant) == ("anthropic/claude-sonnet-5.5", "draft-b")


@pytest.mark.usefixtures("database")
def test_usage_records_are_append_only(sessions, ctx, platform_keys):
    with tenant_session(sessions, ctx) as s:
        client(FakeProvider((200, ok_body())), platform_keys).complete(s, "draft", MESSAGES)
    for sql in ("UPDATE usage_records SET cost_usd = 0", "DELETE FROM usage_records"):
        with pytest.raises(ProgrammingError, match="permission denied"), tenant_session(sessions, ctx) as s:
            s.execute(text(sql))


# ── cost and quality per article ────────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("database")
def test_article_cost_includes_its_lead_and_flags_unknown_costs(sessions, ctx, platform_keys):
    provider = FakeProvider((200, ok_body(cost=0.002)), (200, ok_body(cost=0.03)), (200, ok_body(cost=None)))
    llm = client(provider, platform_keys)
    with tenant_session(sessions, ctx) as s:
        lead, _ = leads.get_or_create(s, source_url="https://example.org/cost-test", title="Cost test")
        llm.complete(s, "seo", MESSAGES, lead_id=lead.id)  # scoring, before the article exists
        art = workflow.create_article(s, title="T", body_html="<p>B</p>", lead_id=lead.id)
        llm.complete(s, "draft", MESSAGES, article_id=art.id, lead_id=lead.id)
        llm.complete(s, "rewrite", MESSAGES, article_id=art.id, lead_id=lead.id)
    with tenant_session(sessions, ctx) as s:
        summary = usage.for_article(s, art.id)
    assert summary.calls == 3 and float(summary.cost_usd) == pytest.approx(0.032)
    assert summary.cost_complete is False  # the rewrite reported no cost
    assert set(summary.models) == {"seo", "draft", "rewrite"} and summary.key_sources == {"platform"}


@pytest.mark.usefixtures("database")
def test_edit_share_measures_human_changes(sessions, two_tenants):
    machine = dataclasses.replace(two_tenants[0], actor="system:pipeline")
    editor = dataclasses.replace(two_tenants[0], actor="user:editor")
    checks = dict.fromkeys(workflow.REQUIRED_CHECKLIST, True)
    body = "<p>" + " ".join(f"word{i}" for i in range(100)) + "</p>"
    with tenant_session(sessions, machine) as s:
        as_written = workflow.create_article(s, title="Same", body_html=body)
        edited = workflow.create_article(s, title="Edited", body_html=body)
        workflow.submit_for_review(s, as_written.id)
        workflow.submit_for_review(s, edited.id)
    with tenant_session(sessions, editor) as s:
        assert signals.edit_share(s, as_written.id) is None  # not approved yet
        workflow.approve(s, as_written.id, s.get(Article, as_written.id).current_revision_id, checks)
        changed = body.replace("word1 ", "changed ").replace("word2 ", "also-changed ")
        rev = workflow.add_revision(s, edited.id, title="Edited", body_html=changed, origin="human_edit")
        workflow.approve(s, edited.id, rev.id, checks)
        assert signals.edit_share(s, as_written.id) == 0.0
        share = signals.edit_share(s, edited.id)
        report = signals.report(s, edited.id)
    assert 0 < share < 0.1
    assert report.approval == "human" and report.edit_share == share and report.usage.calls == 0
