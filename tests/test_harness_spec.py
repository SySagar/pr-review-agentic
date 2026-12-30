"""Tests for validated harness YAML, config hashing, and the component registry."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.harness_spec import (
    HarnessConfigError,
    build_runtime,
    load_harness_file,
    load_harness_yaml,
)
from harness.registry import ComponentRef, ComponentRegistry, build_default_registry
from tests.factories.harness_factory import build_harness_yaml

BASELINE_PATH = Path(__file__).resolve().parent.parent / "harness_baseline.yml"


def test_baseline_yaml_loads_and_matches_current_defaults() -> None:
    """The committed baseline config is valid and describes the current pipeline."""

    spec = load_harness_file(BASELINE_PATH)

    assert {
        "version": spec.version,
        "name": spec.name,
        "context": spec.context.model_dump(mode="json"),
        "agents": list(spec.agents),
        "policy": spec.policy.model_dump(mode="json"),
        "memory": spec.memory.model_dump(mode="json"),
        "routing": spec.routing.as_map(),
        "fallback": spec.fallback,
        "observability": spec.observability.model_dump(mode="json"),
    } == {
        "version": 1,
        "name": "baseline",
        "context": {
            "provider": "diff_only",
            "tools": [],
            "git_history": False,
            "conventions_file": None,
            "inline_max_bytes": 12000,
            "artifact_ttl_seconds": 900,
            "max_context_bytes": 24000,
        },
        "agents": ["validation", "security", "performance"],
        "policy": {
            "min_confidence": 0.5,
            "critical": "downgrade_never_drop",
            "verify_lines": True,
            "dedupe": True,
        },
        "memory": {"provider": "none", "path": None},
        "routing": {
            "triage": "fast",
            "validation": "fast",
            "security": "fast",
            "performance": "fast",
            "judge": "strong",
        },
        "fallback": None,
        "observability": {"trace": "jsonl", "capture_content": False},
    }
    assert set(spec.providers) == {"fast", "strong"}
    assert spec.providers["fast"].model_dump(mode="json") == {
        "kind": "openai_compatible",
        "base_url_env": "LLM_BASE_URL",
        "model_env": "LLM_MODEL",
        "api_key_env": "LLM_API_KEY",
        "input_cost_per_million": None,
        "output_cost_per_million": None,
    }
    assert spec.providers["strong"].base_url_env == "STRONG_LLM_BASE_URL"
    assert len(spec.config_hash) == 64


def test_minimal_config_uses_defaults() -> None:
    """Only name and providers are required; other sections have safe defaults."""

    spec = load_harness_yaml(
        """
        version: 1
        name: minimal
        providers:
          fast:
            base_url_env: LLM_BASE_URL
            model_env: LLM_MODEL
        """
    )

    assert {
        "context": spec.context.provider,
        "agents": spec.agents,
        "confidence": spec.policy.min_confidence,
        "budget": spec.budget.model_dump(mode="json"),
        "judge": spec.routing.judge,
    } == {
        "context": "diff_only",
        "agents": ("validation", "security", "performance"),
        "confidence": 0.5,
        "budget": {
            "max_llm_calls": 6,
            "max_tokens": 60000,
            "max_seconds": 300,
            "max_tool_calls": 12,
        },
        "judge": "fast",
    }


def test_unknown_top_level_slot_is_rejected() -> None:
    """A misspelled or unknown section fails before any LLM call."""

    text = build_harness_yaml() + "\nunknown_slot: true\n"

    with pytest.raises(HarnessConfigError, match="Extra inputs are not permitted"):
        load_harness_yaml(text)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"context": {"provider": "magic"}}, "unknown implementation 'magic'"),
        ({"agents": ["ghost"]}, "unknown implementation 'ghost'"),
        ({"memory": {"provider": "redis"}}, "unknown implementation 'redis'"),
        ({"verification": {"provider": "vibes"}}, "unknown implementation 'vibes'"),
        ({"observability": {"trace": "stdout"}}, "unknown implementation 'stdout'"),
        ({"context": {"tools": ["delete_file"]}}, "unknown implementation 'delete_file'"),
    ],
)
def test_unknown_implementation_is_rejected(overrides: dict, message: str) -> None:
    """Every slot validates its selected implementation against the registry."""

    with pytest.raises(HarnessConfigError, match=message):
        load_harness_yaml(build_harness_yaml(**overrides))


def test_invalid_ranges_are_rejected() -> None:
    """Out-of-range numeric settings fail validation."""

    with pytest.raises(HarnessConfigError, match="min_confidence"):
        load_harness_yaml(build_harness_yaml(policy={"min_confidence": 1.5}))
    with pytest.raises(HarnessConfigError, match="max_llm_calls"):
        load_harness_yaml(build_harness_yaml(budget={"max_llm_calls": 0}))
    with pytest.raises(HarnessConfigError, match="inline_max_bytes"):
        load_harness_yaml(
            build_harness_yaml(context={"inline_max_bytes": 30000, "max_context_bytes": 24000})
        )
    with pytest.raises(HarnessConfigError, match="artifact_ttl_seconds"):
        load_harness_yaml(build_harness_yaml(context={"artifact_ttl_seconds": 0}))


def test_routing_and_fallback_must_reference_known_providers() -> None:
    """One-to-one routing and optional fallback must point to configured profiles."""

    with pytest.raises(HarnessConfigError, match="routing.judge references unknown provider"):
        load_harness_yaml(build_harness_yaml(routing={"judge": "strong"}))
    with pytest.raises(HarnessConfigError, match="fallback references unknown provider"):
        load_harness_yaml(build_harness_yaml(fallback="local"))


def test_memory_provider_path_requires_a_path() -> None:
    """Providers that read a file require an explicit path."""

    with pytest.raises(HarnessConfigError, match="memory.path is required"):
        load_harness_yaml(build_harness_yaml(memory={"provider": "ignore_file"}))
    with pytest.raises(HarnessConfigError, match="memory.path is required"):
        load_harness_yaml(build_harness_yaml(memory={"provider": "repo_conventions"}))


def test_duplicate_agents_and_tools_are_rejected() -> None:
    """Agent and tool lists are unambiguous."""

    with pytest.raises(HarnessConfigError, match="agents must not contain duplicates"):
        load_harness_yaml(build_harness_yaml(agents=["security", "security"]))
    with pytest.raises(HarnessConfigError, match="tools must not contain duplicates"):
        load_harness_yaml(build_harness_yaml(context={"tools": ["grep", "grep"]}))


def test_provider_env_names_are_validated() -> None:
    """Provider entries reference env variable names, not URLs or secret values."""

    with pytest.raises(HarnessConfigError, match="invalid environment variable name"):
        load_harness_yaml(build_harness_yaml(providers={"fast": {"api_key_env": "bad-name"}}))
    with pytest.raises(HarnessConfigError, match="unknown provider profile"):
        load_harness_yaml(
            build_harness_yaml(
                providers={
                    "Fast Profile": {
                        "base_url_env": "LLM_BASE_URL",
                        "model_env": "LLM_MODEL",
                    }
                }
            )
        )


def test_validation_errors_do_not_echo_secret_values() -> None:
    """A secret accidentally placed in YAML is never echoed in an error message."""

    secret = "sk-super-secret-value"
    text = build_harness_yaml(providers={"fast": {"api_key": secret}})

    with pytest.raises(HarnessConfigError) as exc_info:
        load_harness_yaml(text)

    assert "api_key" in str(exc_info.value)
    assert secret not in str(exc_info.value)


def test_malformed_yaml_error_does_not_echo_config_content() -> None:
    """YAML parse errors report location only, not line content."""

    secret = "sk-super-secret-value"
    with pytest.raises(HarnessConfigError) as exc_info:
        load_harness_yaml(f"name: test\nsecret: {secret}\nbroken: [unclosed\n")

    assert "YAML parse error" in str(exc_info.value)
    assert secret not in str(exc_info.value)


def test_config_hash_is_stable_and_changes_with_effective_settings() -> None:
    """Whitespace/comments do not change the hash; effective values do."""

    first = load_harness_yaml(build_harness_yaml())
    reordered = load_harness_yaml(
        "# comment\n" + build_harness_yaml(name="test-harness", policy={"min_confidence": 0.5})
    )
    changed = load_harness_yaml(build_harness_yaml(policy={"min_confidence": 0.7}))

    assert first.config_hash == reordered.config_hash
    assert first.config_hash != changed.config_hash


def test_registry_supports_custom_implementations_without_loader_changes() -> None:
    """A custom registry can add a new implementation; the YAML loader needs no edit."""

    registry = build_default_registry()
    fake = object()
    registry.register("context", "fake_context", lambda: fake)

    spec = load_harness_yaml(
        build_harness_yaml(context={"provider": "fake_context"}),
        registry=registry,
    )
    runtime = build_runtime(spec, registry=registry)

    assert spec.context.provider == "fake_context"
    assert runtime.component("context", "fake_context") is fake


def test_registry_rejects_duplicates_and_unknown_components() -> None:
    """Registry errors are explicit and list known implementation names."""

    registry = ComponentRegistry()
    registry.register("context", "one", lambda: object())

    with pytest.raises(ValueError, match="already registered"):
        registry.register("context", "one", lambda: object())
    with pytest.raises(ValueError, match="unknown implementation 'two' for slot 'context'"):
        registry.resolve("context", "two")
    assert registry.names("context") == frozenset({"one"})
    assert registry.slots() == frozenset({"context"})
    assert registry.has("context", "one")
    assert ("context", "one") in registry


def test_build_runtime_resolves_selected_components_and_allows_overrides() -> None:
    """The runtime factory builds only selected components and accepts test fakes."""

    spec = load_harness_yaml(build_harness_yaml())
    fake_agent = object()
    runtime = build_runtime(spec, overrides={("agents", "security"): fake_agent})

    assert runtime.config_hash == spec.config_hash
    assert runtime.component("agents", "security") is fake_agent
    assert runtime.component("agents", "validation") == ComponentRef("agents", "validation")
    assert runtime.component("context", "diff_only") == ComponentRef("context", "diff_only")
    assert runtime.component("memory", "none") == ComponentRef("memory", "none")
    with pytest.raises(KeyError, match="component not selected"):
        runtime.component("context", "repo_tools")


def test_loading_missing_file_reports_actionable_error(tmp_path: Path) -> None:
    """A missing harness file fails with a clear config error."""

    missing = tmp_path / "missing.yaml"
    with pytest.raises(HarnessConfigError, match="could not read harness config"):
        load_harness_file(missing)


def test_empty_and_non_mapping_yaml_are_rejected() -> None:
    """Empty files and non-mapping roots are invalid harness configs."""

    with pytest.raises(HarnessConfigError, match="empty"):
        load_harness_yaml("   \n")
    with pytest.raises(HarnessConfigError, match="root must be a mapping"):
        load_harness_yaml("- one\n- two\n")


def test_default_factory_returns_placeholder_refs_for_all_defaults() -> None:
    """Default registry covers every implementation named in the baseline."""

    registry = build_default_registry()
    spec = load_harness_yaml(build_harness_yaml(), registry=registry)

    assert registry.names("agents") >= frozenset(spec.agents)
    assert registry.names("context") >= frozenset({spec.context.provider})
    assert registry.names("memory") >= frozenset({spec.memory.provider})
