"""Offline tests for provider selection, lazy clients, and fallback behavior."""

from __future__ import annotations

import asyncio

import pytest

from harness.errors import LLMError, LLMResponseError, ProviderConfigurationError
from harness.observability import BudgetExceeded
from harness.routing import ModelRouter
from harness.utils import resolve_env_value
from tests.factories.observability_factory import build_budget, build_trace
from tests.factories.routing_factory import build_model_router


def test_resolve_env_value_prefers_configured_value_then_default() -> None:
    assert (
        resolve_env_value(
            {"PROFILE_MODEL": " model-id "},
            "PROFILE_MODEL",
            profile="fast",
            default="fallback-model",
        )
        == "model-id"
    )
    assert (
        resolve_env_value({}, "PROFILE_MODEL", profile="fast", default="fallback-model")
        == "fallback-model"
    )
    with pytest.raises(ProviderConfigurationError, match="PROFILE_MODEL"):
        resolve_env_value({}, "PROFILE_MODEL", profile="local")


def test_role_selection_is_one_to_one_and_clients_are_lazy_and_cached() -> None:
    router, factory = build_model_router()

    assert router.profile_for_role("security") == "fast"
    assert router.profile_for_role("judge") == "fast"
    assert factory.created == []

    client = router.client_for_role("security")
    assert router.client_for_role("validation") is client
    assert [item["profile_name"] for item in factory.created] == ["fast"]

    with pytest.raises(ValueError, match="unknown model routing role"):
        router.client_for_role("unknown")


def test_fallback_is_tried_once_and_uses_its_profile_and_model(caplog) -> None:
    trace = build_trace()
    router, factory = build_model_router(
        outcomes={
            "fast": [LLMError("primary endpoint unavailable")],
            "local": [{"ok": True}],
        },
        trace=trace,
    )

    result = asyncio.run(router.chat_json("security", "system", "user"))

    assert result == {"ok": True}
    assert [entry["profile_name"] for entry in factory.created] == ["fast", "local"]
    assert factory.created[1]["max_retries"] == 0
    assert [
        event.get("profile")
        for event in trace.events
        if event["event"].startswith("provider_fallback")
    ] == ["local", "local"]
    assert factory.clients["local"].calls == [("system", "user")]
    assert not [record for record in caplog.records if "fallback inactive" in record.message]


def test_fallback_uses_single_attempt_even_if_profile_client_was_already_created() -> None:
    router, factory = build_model_router(
        outcomes={"fast": [LLMError("primary unavailable")], "strong": [{"ok": True}]},
        routing={"judge": "strong"},
        fallback="strong",
    )
    router.client_for_role("judge")

    assert asyncio.run(router.chat_json("security", "system", "user")) == {"ok": True}
    strong_clients = [entry for entry in factory.created if entry["profile_name"] == "strong"]
    assert [entry["max_retries"] for entry in strong_clients] == [2, 0]


def test_missing_local_fallback_env_logs_once_and_preserves_primary_error(caplog) -> None:
    router, _factory = build_model_router(
        outcomes={"fast": [LLMError("primary unavailable"), LLMError("primary unavailable")]},
        env={
            "LLM_BASE_URL": "https://fast.example/v1",
            "LLM_MODEL": "fast-model",
        },
    )

    for _ in range(2):
        with pytest.raises(LLMError, match="primary unavailable"):
            asyncio.run(router.chat_json("security", "system", "user"))

    unavailable = [
        record.message
        for record in caplog.records
        if record.message == "local fallback inactive/unavailable"
    ]
    assert unavailable == ["local fallback inactive/unavailable"]


@pytest.mark.parametrize("error", [BudgetExceeded("max_llm_calls"), LLMResponseError("bad JSON")])
def test_budget_or_bad_response_does_not_trigger_fallback(error: Exception) -> None:
    router, factory = build_model_router(outcomes={"fast": [error]})

    with pytest.raises(type(error)):
        asyncio.run(router.chat_json("security", "system", "user"))

    assert [entry["profile_name"] for entry in factory.created] == ["fast"]


def test_exhausted_shared_budget_prevents_fallback_attempt() -> None:
    budget = build_budget(max_llm_calls=1)
    router, factory = build_model_router(
        outcomes={"fast": [LLMError("primary unavailable")]},
        budget=budget,
    )

    with pytest.raises(BudgetExceeded, match="max_llm_calls"):
        asyncio.run(router.chat_json("security", "system", "user"))

    assert [entry["profile_name"] for entry in factory.created] == ["fast", "local"]


def test_provider_settings_use_the_configured_environment_names() -> None:
    settings_seen = []

    def factory(**kwargs):
        settings_seen.append(kwargs["settings"])
        return object()

    spec_router, _factory = build_model_router()
    router = ModelRouter(
        spec_router.spec,
        env={
            "LLM_BASE_URL": "https://fast.example/v1",
            "LLM_MODEL": "fast-model",
            "LLM_API_KEY": "secret-fast",
        },
        client_factory=factory,
    )

    router.client_for_role("security")

    assert settings_seen[0].llm_base_url == "https://fast.example/v1"
    assert settings_seen[0].llm_model == "fast-model"
    assert "secret-fast" not in repr(settings_seen[0])


def test_router_passes_profile_identity_and_costs_into_lazily_built_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = []

    class CapturingClient:
        def __init__(self, settings, **kwargs):
            captured.append((settings, kwargs))

    monkeypatch.setattr("harness.routing.LLMClient", CapturingClient)
    spec_router, _factory = build_model_router(
        fallback=None,
        providers={
            "fast": {
                "base_url_env": "LLM_BASE_URL",
                "model_env": "LLM_MODEL",
                "input_cost_per_million": 0.25,
                "output_cost_per_million": 0.75,
            }
        },
    )
    router = ModelRouter(
        spec_router.spec,
        env={"LLM_BASE_URL": "https://fast.example/v1", "LLM_MODEL": "fast-model"},
    )

    router.client_for_role("security")

    settings, options = captured[0]
    assert (settings.llm_base_url, settings.llm_model) == (
        "https://fast.example/v1",
        "fast-model",
    )
    assert {
        "profile_name": options["profile_name"],
        "max_retries": options["max_retries"],
        "input_cost_per_million": options["input_cost_per_million"],
        "output_cost_per_million": options["output_cost_per_million"],
    } == {
        "profile_name": "fast",
        "max_retries": 2,
        "input_cost_per_million": 0.25,
        "output_cost_per_million": 0.75,
    }


def test_optional_strong_profile_is_only_built_when_selected() -> None:
    router, factory = build_model_router(
        routing={"judge": "strong"},
    )

    router.client_for_role("security")

    assert [entry["profile_name"] for entry in factory.created] == ["fast"]
    router.client_for_role("judge")
    assert [entry["profile_name"] for entry in factory.created] == ["fast", "strong"]
