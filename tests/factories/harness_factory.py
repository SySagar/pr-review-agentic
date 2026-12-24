"""Factories for harness-spec tests."""

from __future__ import annotations

import copy
from typing import Any

import yaml


def _default_harness_data() -> dict[str, Any]:
    """Return a fresh copy of the default valid harness config dictionary."""

    return {
        "version": 1,
        "name": "test-harness",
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
        "providers": {
            "fast": {
                "kind": "openai_compatible",
                "base_url_env": "LLM_BASE_URL",
                "model_env": "LLM_MODEL",
                "api_key_env": "LLM_API_KEY",
            }
        },
        "routing": {
            "triage": "fast",
            "validation": "fast",
            "security": "fast",
            "performance": "fast",
            "judge": "fast",
        },
        "fallback": None,
        "budget": {
            "max_llm_calls": 6,
            "max_tokens": 60000,
            "max_seconds": 300,
            "max_tool_calls": 12,
        },
        "observability": {"trace": "jsonl", "capture_content": False},
        "verification": {"provider": "deterministic", "lint": "ruff"},
        "publish": {"dry_run": False},
    }


def _merge(base: dict[str, Any], overrides: dict[str, Any]) -> None:
    """Recursively merge ``overrides`` into ``base`` in place."""

    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)


def build_harness_data(**overrides: Any) -> dict[str, Any]:
    """Build a valid harness config dictionary with optional section overrides.

    Nested mappings are merged recursively, so a test can override one field
    such as ``policy={"min_confidence": 0.7}`` without restating the whole
    policy section. Lists and scalar values replace the default value.
    """

    data = _default_harness_data()
    _merge(data, overrides)
    return data


def build_harness_yaml(**overrides: Any) -> str:
    """Build valid harness YAML text from the default config plus overrides."""

    return yaml.safe_dump(build_harness_data(**overrides), sort_keys=False)
