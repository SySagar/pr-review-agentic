"""Factories and fakes for provider-routing tests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from harness.harness_spec import HarnessSpec, load_harness_yaml
from harness.observability import BudgetGuard, NoOpBudgetGuard, TraceRecorder
from harness.routing import ModelRouter
from tests.factories.harness_factory import build_harness_yaml


class ScriptedRoutedClient:
    """Fake model client that returns or raises scripted outcomes."""

    def __init__(self, *outcomes: Any, budget: BudgetGuard | NoOpBudgetGuard) -> None:
        self.outcomes = list(outcomes)
        self.budget = budget
        self.calls: list[tuple[str, str]] = []

    async def chat_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        self.budget.reserve_llm_call()
        self.calls.append((system_prompt, user_prompt))
        if not self.outcomes:
            raise AssertionError("unexpected routed LLM call")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class ScriptedClientFactory:
    """Build and record fake clients for each lazily selected profile."""

    def __init__(self, outcomes: Mapping[str, list[Any]]) -> None:
        self.outcomes = {name: list(items) for name, items in outcomes.items()}
        self.clients: dict[str, ScriptedRoutedClient] = {}
        self.created: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> ScriptedRoutedClient:
        name = kwargs["profile_name"]
        self.created.append(kwargs)
        client = ScriptedRoutedClient(*self.outcomes.get(name, []), budget=kwargs["budget"])
        self.clients[name] = client
        return client


def build_routing_spec(**overrides: Any) -> HarnessSpec:
    """Build a valid harness with hosted and local profiles for routing tests."""

    providers = {
        "fast": {
            "base_url_env": "LLM_BASE_URL",
            "model_env": "LLM_MODEL",
            "api_key_env": "LLM_API_KEY",
        },
        "strong": {
            "base_url_env": "STRONG_LLM_BASE_URL",
            "model_env": "STRONG_LLM_MODEL",
            "api_key_env": "STRONG_LLM_API_KEY",
        },
        "local": {
            "kind": "ollama",
            "base_url_env": "OLLAMA_BASE_URL",
            "model_env": "OLLAMA_MODEL",
        },
    }
    overrides.setdefault("providers", providers)
    overrides.setdefault("fallback", "local")
    return load_harness_yaml(build_harness_yaml(**overrides))


def build_model_router(
    *,
    outcomes: Mapping[str, list[Any]] | None = None,
    env: Mapping[str, str] | None = None,
    budget: BudgetGuard | None = None,
    trace: TraceRecorder | None = None,
    **spec_overrides: Any,
) -> tuple[ModelRouter, ScriptedClientFactory]:
    factory = ScriptedClientFactory(outcomes or {})
    router = ModelRouter(
        build_routing_spec(**spec_overrides),
        env=env
        or {
            "LLM_BASE_URL": "https://fast.example/v1",
            "LLM_MODEL": "fast-model",
            "LLM_API_KEY": "fast-secret",
            "STRONG_LLM_BASE_URL": "https://strong.example/v1",
            "STRONG_LLM_MODEL": "strong-model",
            "STRONG_LLM_API_KEY": "strong-secret",
            "OLLAMA_BASE_URL": "http://localhost:11434/v1",
            "OLLAMA_MODEL": "local-model",
        },
        client_factory=factory,
        budget=budget,
        trace=trace,
    )
    return router, factory
