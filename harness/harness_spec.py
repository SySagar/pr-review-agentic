"""Load, validate, and assemble a harness configuration from YAML."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from harness.registry import ComponentRegistry, UnknownComponentError, build_default_registry

__all__ = [
    "BudgetSpec",
    "ContextSpec",
    "HarnessConfigError",
    "HarnessRuntime",
    "HarnessSpec",
    "MemorySpec",
    "ObservabilitySpec",
    "PolicySpec",
    "ProviderProfile",
    "ProviderSpec",
    "PublishSpec",
    "RoutingSpec",
    "VerificationSpec",
    "build_runtime",
    "load_harness_file",
    "load_harness_yaml",
    "validate_implementations",
]

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
ProviderProfile = Literal["fast", "strong", "local"]
_PROVIDER_PROFILES = frozenset(get_args(ProviderProfile))


class HarnessConfigError(ValueError):
    """Invalid harness config; messages omit raw values to avoid leaking secrets."""


class _Section(BaseModel):
    """Shared strict and immutable settings for each YAML section."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class ContextSpec(_Section):
    """Select a context provider, optional tools, and context size limits."""

    provider: str = "diff_only"
    tools: tuple[str, ...] = ()
    git_history: bool = False
    conventions_file: str | None = None
    inline_max_bytes: int = Field(default=12000, gt=0)
    artifact_ttl_seconds: int = Field(default=900, gt=0)
    max_context_bytes: int = Field(default=24000, gt=0)

    @field_validator("tools")
    @classmethod
    def _unique_tools(cls, tools: tuple[str, ...]) -> tuple[str, ...]:
        """Require non-empty, unique tool names."""

        if any(not tool for tool in tools):
            raise ValueError("context tools must not contain blank names")
        if len(set(tools)) != len(tools):
            raise ValueError("context tools must not contain duplicates")
        return tools

    @model_validator(mode="after")
    def _check_byte_budget(self) -> ContextSpec:
        """Ensure the inline diff allowance fits inside the total context budget."""

        if self.inline_max_bytes > self.max_context_bytes:
            raise ValueError("inline_max_bytes must not exceed max_context_bytes")
        return self


class PolicySpec(_Section):
    """Set finding confidence, critical-finding handling, verification, and dedupe policy."""

    min_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    critical: Literal["downgrade_never_drop"] = "downgrade_never_drop"
    verify_lines: bool = True
    dedupe: bool = True


class MemorySpec(_Section):
    """Select run-only memory; file-based providers require a repository path."""

    provider: str = "none"
    path: str | None = None

    @model_validator(mode="after")
    def _check_path(self) -> MemorySpec:
        """Require a path when the memory provider reads a repository file."""

        if self.provider in {"ignore_file", "repo_conventions"} and not self.path:
            raise ValueError(f"memory.path is required for {self.provider!r}")
        return self


class ProviderSpec(_Section):
    """Describe a model endpoint using environment-variable names, not secret values."""

    kind: Literal["openai_compatible", "ollama"] = "openai_compatible"
    base_url_env: str = Field(min_length=1)
    model_env: str = Field(min_length=1)
    api_key_env: str | None = None
    input_cost_per_million: float | None = Field(default=None, ge=0)
    output_cost_per_million: float | None = Field(default=None, ge=0)

    @field_validator("base_url_env", "model_env", "api_key_env")
    @classmethod
    def _check_env_name(cls, name: str | None) -> str | None:
        """Accept only uppercase environment-variable names."""

        if name is not None and not _ENV_NAME.fullmatch(name):
            raise ValueError("invalid environment variable name")
        return name


class RoutingSpec(_Section):
    """Map each review role to exactly one configured provider profile."""

    triage: ProviderProfile = "fast"
    validation: ProviderProfile = "fast"
    security: ProviderProfile = "fast"
    performance: ProviderProfile = "fast"
    judge: ProviderProfile = "fast"

    def as_map(self) -> dict[str, str]:
        """Return the role-to-profile mapping as a plain dictionary."""

        return self.model_dump()


class BudgetSpec(_Section):
    """Set maximum LLM calls, tokens, run duration, and tool calls."""

    max_llm_calls: int = Field(default=6, gt=0)
    max_tokens: int = Field(default=60000, gt=0)
    max_seconds: int = Field(default=300, gt=0)
    max_tool_calls: int = Field(default=12, ge=0)


class ObservabilitySpec(_Section):
    """Select the trace sink and whether sensitive prompt content may be captured."""

    trace: str = "jsonl"
    capture_content: bool = False


class VerificationSpec(_Section):
    """Select deterministic verification and lint implementations."""

    provider: str = "deterministic"
    lint: str = "ruff"


class PublishSpec(_Section):
    """Choose whether the final review is printed or posted."""

    dry_run: bool = False


class HarnessSpec(_Section):
    """Validated settings for all configurable harness components."""

    version: Literal[1] = 1
    name: str = Field(min_length=1)
    context: ContextSpec = Field(default_factory=ContextSpec)
    agents: tuple[str, ...] = ("validation", "security", "performance")
    policy: PolicySpec = Field(default_factory=PolicySpec)
    memory: MemorySpec = Field(default_factory=MemorySpec)
    providers: dict[str, ProviderSpec] = Field(min_length=1)
    routing: RoutingSpec = Field(default_factory=RoutingSpec)
    fallback: ProviderProfile | None = None
    budget: BudgetSpec = Field(default_factory=BudgetSpec)
    observability: ObservabilitySpec = Field(default_factory=ObservabilitySpec)
    verification: VerificationSpec = Field(default_factory=VerificationSpec)
    publish: PublishSpec = Field(default_factory=PublishSpec)

    @field_validator("agents")
    @classmethod
    def _unique_agents(cls, agents: tuple[str, ...]) -> tuple[str, ...]:
        """Require non-empty, unique agent names."""

        if any(not agent for agent in agents):
            raise ValueError("agents must not contain blank names")
        if len(set(agents)) != len(agents):
            raise ValueError("agents must not contain duplicates")
        return agents

    @field_validator("providers")
    @classmethod
    def _check_profile_names(cls, providers: dict[str, ProviderSpec]) -> dict[str, ProviderSpec]:
        """Restrict profile names to the supported v1 profiles."""

        if any(name not in _PROVIDER_PROFILES for name in providers):
            raise ValueError("unknown provider profile; expected fast, strong, or local")
        return providers

    @model_validator(mode="after")
    def _check_profile_references(self) -> HarnessSpec:
        """Ensure role routing and optional fallback reference configured profiles."""

        for role, profile in self.routing.as_map().items():
            if profile not in self.providers:
                raise ValueError(f"routing.{role} references unknown provider {profile!r}")
        if self.fallback is not None and self.fallback not in self.providers:
            raise ValueError(f"fallback references unknown provider {self.fallback!r}")
        return self

    @property
    def config_hash(self) -> str:
        """Hash the normalized effective config; comments and YAML key order do not matter."""

        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class HarnessRuntime:
    """Immutable per-run bundle of the validated config and selected components."""

    spec: HarnessSpec
    config_hash: str
    components: Mapping[tuple[str, str], Any]

    def component(self, slot: str, name: str) -> Any:
        """Return the selected implementation, or explain that it is not in this run."""

        try:
            return self.components[(slot, name)]
        except KeyError:
            raise KeyError(f"component not selected for this run: {slot}:{name}") from None


def _selected_components(spec: HarnessSpec) -> list[tuple[str, str]]:
    """List the distinct registry entries selected by the harness config."""

    selected = [("context", spec.context.provider)]
    selected.extend(("tools", tool) for tool in spec.context.tools)
    selected.extend(("agents", agent) for agent in spec.agents)
    selected.extend(
        [
            ("memory", spec.memory.provider),
            ("verification", spec.verification.provider),
            ("observability", spec.observability.trace),
        ]
    )
    return list(dict.fromkeys(selected))


def validate_implementations(
    spec: HarnessSpec,
    registry: ComponentRegistry | None = None,
) -> None:
    """Fail if the registry does not know any implementation selected by ``spec``."""

    active_registry = registry or build_default_registry()
    for slot, name in _selected_components(spec):
        try:
            active_registry.resolve(slot, name)
        except UnknownComponentError as exc:
            raise HarnessConfigError(str(exc)) from None


def build_runtime(
    spec: HarnessSpec,
    *,
    registry: ComponentRegistry | None = None,
    overrides: Mapping[tuple[str, str], Any] | None = None,
) -> HarnessRuntime:
    """Build selected components; ``overrides`` lets tests supply fakes.

    ``overrides`` maps ``(slot, name)`` to an already-built object. Other
    selected components are created by calling their registered factories.
    """

    active_registry = registry or build_default_registry()
    validate_implementations(spec, active_registry)
    overrides = overrides or {}
    components = {
        key: overrides[key] if key in overrides else active_registry.resolve(*key)()
        for key in _selected_components(spec)
    }
    return HarnessRuntime(spec, spec.config_hash, MappingProxyType(components))


def _validation_message(exc: ValidationError) -> str:
    """Format Pydantic locations and messages without echoing invalid input values."""

    return "; ".join(
        f"{'.'.join(map(str, error['loc'])) or 'harness'}: {error['msg']}"
        for error in exc.errors(include_input=False)
    ) or "invalid harness config"


def load_harness_yaml(
    text: str,
    *,
    registry: ComponentRegistry | None = None,
    source: str = "<string>",
) -> HarnessSpec:
    """Safely parse YAML, validate its schema, then verify registry selections."""

    if not text.strip():
        raise HarnessConfigError(f"{source}: harness config is empty")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise HarnessConfigError(f"{source}: YAML parse error{location}") from None
    if not isinstance(data, dict):
        raise HarnessConfigError(f"{source}: harness config root must be a mapping")
    try:
        spec = HarnessSpec.model_validate(data)
    except ValidationError as exc:
        raise HarnessConfigError(f"{source}: {_validation_message(exc)}") from None
    try:
        validate_implementations(spec, registry)
    except HarnessConfigError as exc:
        raise HarnessConfigError(f"{source}: {exc}") from None
    return spec


def load_harness_file(
    path: str | Path,
    *,
    registry: ComponentRegistry | None = None,
) -> HarnessSpec:
    """Read a YAML file and pass its contents through the standard validator."""

    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        raise HarnessConfigError(f"could not read harness config: {config_path}") from None
    return load_harness_yaml(text, registry=registry, source=str(config_path))
