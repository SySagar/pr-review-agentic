"""Lazy provider-profile construction and role-based model routing - connects a configured
review role—like security or judge—to the LLM profile it should use, such as fast or strong."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from typing import Any

from harness.config import DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL, Settings
from harness.errors import LLMError, LLMResponseError, ProviderConfigurationError
from harness.harness_spec import HarnessSpec, ProviderSpec
from harness.llm import MAX_RETRIES, LLMClient
from harness.observability import (
    BudgetExceeded,
    BudgetGuard,
    NoOpBudgetGuard,
    NoOpTraceRecorder,
    TraceRecorder,
)
from harness.utils import resolve_env_value

logger = logging.getLogger(__name__)

__all__ = ["ModelRouter", "ProviderConfigurationError"]


class ModelRouter:
    """Resolve review roles to one provider profile and lazily cache clients."""

    def __init__(
        self,
        spec: HarnessSpec,
        *,
        env: Mapping[str, str] | None = None,
        client_factory: Callable[..., LLMClient] | None = None,
        trace: TraceRecorder | None = None,
        budget: BudgetGuard | NoOpBudgetGuard | None = None,
    ) -> None:
        self.spec = spec
        self._env = os.environ if env is None else env
        self._client_factory = (
            client_factory if client_factory is not None else self._default_client_factory
        )
        self._trace = trace if trace is not None else NoOpTraceRecorder()
        self._budget = budget if budget is not None else NoOpBudgetGuard()
        self._clients: dict[
            tuple[str, bool], LLMClient
        ] = {}  # IN-MEMORY cache of (profile_name, fallback) -> LLMClient
        self._fallback_unavailable_logged = False

    def profile_for_role(self, role: str) -> str:
        """Return the single configured profile for a review role."""

        try:
            return self.spec.routing.as_map()[role]
        except KeyError:
            raise ValueError(f"unknown model routing role: {role}") from None

    def client_for_role(self, role: str) -> LLMClient:
        """Return the lazily constructed client selected for ``role``."""

        return self._client(self.profile_for_role(role))

    async def chat_json(self, role: str, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """Call the role's primary profile, then the optional fallback once."""

        primary_profile = self.profile_for_role(role)
        try:
            return await self._client(primary_profile).chat_json(system_prompt, user_prompt)
        except (BudgetExceeded, LLMResponseError):
            raise
        except LLMError as primary_error:
            fallback_profile = self.spec.fallback
            if fallback_profile is None or fallback_profile == primary_profile:
                raise

            self._trace.emit("provider_fallback_start", profile=fallback_profile, role=role)
            try:
                result = await self._client(fallback_profile, fallback=True).chat_json(
                    system_prompt, user_prompt
                )
            except BudgetExceeded:
                raise
            except LLMError:
                self._log_fallback_unavailable(fallback_profile)
                self._trace.emit(
                    "provider_fallback_end", profile=fallback_profile, status="unavailable"
                )
                raise primary_error from None

            self._trace.emit("provider_fallback_end", profile=fallback_profile, status="finished")
            return result

    def _client(self, profile_name: str, *, fallback: bool = False) -> LLMClient:
        cache_key = (profile_name, fallback)
        if cache_key in self._clients:
            return self._clients[cache_key]

        profile = self.spec.providers.get(profile_name)
        if profile is None:
            raise ProviderConfigurationError(f"provider profile {profile_name!r} is not configured")
        settings = self._settings_for_profile(profile_name, profile)
        client = self._client_factory(
            profile_name=profile_name,
            profile=profile,
            settings=settings,
            max_retries=0 if fallback else MAX_RETRIES,
            trace=self._trace,
            budget=self._budget,
        )
        self._clients[cache_key] = client
        return client

    def _settings_for_profile(self, profile_name: str, profile: ProviderSpec) -> Settings:
        base_url = resolve_env_value(
            self._env,
            profile.base_url_env,
            profile=profile_name,
            default=DEFAULT_LLM_BASE_URL if profile.base_url_env == "LLM_BASE_URL" else None,
        )
        model = resolve_env_value(
            self._env,
            profile.model_env,
            profile=profile_name,
            default=DEFAULT_LLM_MODEL if profile.model_env == "LLM_MODEL" else None,
        )
        api_key = self._env.get(profile.api_key_env, "") if profile.api_key_env else ""
        return Settings(
            _env=self._env,
            llm_base_url=base_url,
            llm_model=model,
            llm_api_key=api_key,
        )

    @staticmethod
    def _default_client_factory(
        *,
        profile_name: str,
        profile: ProviderSpec,
        settings: Settings,
        max_retries: int,
        trace: TraceRecorder,
        budget: BudgetGuard | NoOpBudgetGuard,
    ) -> LLMClient:
        return LLMClient(
            settings,
            max_retries=max_retries,
            trace=trace,
            budget=budget,
            profile_name=profile_name,
            input_cost_per_million=profile.input_cost_per_million,
            output_cost_per_million=profile.output_cost_per_million,
        )

    def _log_fallback_unavailable(self, profile: str) -> None:
        if self._fallback_unavailable_logged:
            return
        self._fallback_unavailable_logged = True
        if profile == "local":
            logger.warning("local fallback inactive/unavailable")
        else:
            logger.warning("configured provider fallback inactive/unavailable")
