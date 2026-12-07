"""Resolve model-specific context windows and compaction budgets."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_FALLBACK_CONTEXT_WINDOW = 65_536
DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT = 95
DEFAULT_AUTO_COMPACT_PERCENT = 90
PROVIDER_MODEL_CATALOG_VERSION = "deepseek-api-2026-11-17"

# Official provider model metadata; user configuration takes precedence.
PROVIDER_MODEL_PROFILES = {
    "deepseek-flash": {
        "context_window": 1_048_576,
        "max_context_window": 1_048_576,
    },
    "deepseek-v4-pro": {
        "context_window": 1_048_576,
        "max_context_window": 1_048_576,
    },
}


@dataclass(frozen=True)
class ModelContextProfile:
    model_id: str
    context_window: int
    max_context_window: int | None
    auto_compact_token_limit: int | None
    effective_context_window_percent: int
    output_reserve_tokens: int
    token_counter: str
    source: str

    @property
    def effective_input_budget(self) -> int:
        percent_budget = self.context_window * self.effective_context_window_percent // 100
        return max(0, percent_budget - self.output_reserve_tokens)

    @property
    def default_compaction_limit(self) -> int:
        return self.context_window * DEFAULT_AUTO_COMPACT_PERCENT // 100

    @property
    def compaction_limit(self) -> int:
        if self.auto_compact_token_limit is None:
            return self.default_compaction_limit
        return min(self.auto_compact_token_limit, self.default_compaction_limit)

    def as_dict(self) -> dict[str, Any]:
        values = asdict(self)
        values.update(
            effective_input_budget=self.effective_input_budget,
            compaction_limit=self.compaction_limit,
            default_compaction_limit=self.default_compaction_limit,
        )
        return values


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if result <= 0 or str(value).strip() != str(result):
        raise ValueError(f"{name} must be a positive integer")
    return result


def _model_id(model: Any) -> str:
    for attribute in ("model_name", "model", "model_id", "name"):
        value = getattr(model, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return type(model).__name__


def _configured_profile(model_id: str) -> tuple[dict[str, Any], str | None]:
    raw_profiles = os.environ.get("BEAR_MODEL_CONTEXT_PROFILES")
    if raw_profiles:
        try:
            profiles = json.loads(raw_profiles)
        except json.JSONDecodeError as exc:
            raise ValueError("BEAR_MODEL_CONTEXT_PROFILES must be a JSON object") from exc
        if not isinstance(profiles, dict):
            raise ValueError("BEAR_MODEL_CONTEXT_PROFILES must be a JSON object")
        candidate = profiles.get(model_id, {})
        if not isinstance(candidate, dict):
            raise ValueError(f"Context profile for {model_id!r} must be an object")
        if candidate:
            return candidate, "model_profile_config"

    single_window = os.environ.get("BEAR_MODEL_CONTEXT_WINDOW")
    if not single_window:
        return {}, None
    bound_model = os.environ.get("BEAR_MODEL_CONTEXT_MODEL_ID") or os.environ.get(
        "ANTHROPIC_MODEL", model_id
    )
    if bound_model != model_id:
        return {}, None
    result: dict[str, Any] = {"context_window": single_window}
    for field, env_name in (
        ("max_context_window", "BEAR_MODEL_MAX_CONTEXT_WINDOW"),
        ("auto_compact_token_limit", "BEAR_MODEL_AUTO_COMPACT_TOKEN_LIMIT"),
        ("effective_context_window_percent", "BEAR_EFFECTIVE_CONTEXT_WINDOW_PERCENT"),
        ("output_reserve_tokens", "BEAR_OUTPUT_RESERVE_TOKENS"),
    ):
        if os.environ.get(env_name):
            result[field] = os.environ[env_name]
    return result, "environment"


def resolve_model_context_profile(model: Any) -> ModelContextProfile:
    """Resolve explicit config first, then model metadata, then a marked fallback."""
    model_id = _model_id(model)
    configured, configured_source = _configured_profile(model_id)
    if not configured and model_id in PROVIDER_MODEL_PROFILES:
        configured = PROVIDER_MODEL_PROFILES[model_id]
        configured_source = f"provider_model_catalog:{PROVIDER_MODEL_CATALOG_VERSION}"
    metadata = getattr(model, "profile", None)
    metadata = metadata if isinstance(metadata, dict) else {}

    max_context = configured.get("max_context_window", metadata.get("max_context_window"))
    if max_context is not None:
        max_context = _positive_int(max_context, "max_context_window")

    configured_window = configured.get("context_window")
    metadata_window = metadata.get("context_window", metadata.get("max_input_tokens"))
    if configured_window is not None:
        context_window = _positive_int(configured_window, "context_window")
        source = configured_source or "environment"
    elif metadata_window is not None:
        context_window = _positive_int(metadata_window, "model metadata context_window")
        source = "model_metadata"
    else:
        fallback = os.environ.get("BEAR_FALLBACK_CONTEXT_WINDOW", DEFAULT_FALLBACK_CONTEXT_WINDOW)
        context_window = _positive_int(fallback, "BEAR_FALLBACK_CONTEXT_WINDOW")
        source = "fallback"
        logger.warning(
            "No context-window metadata for model %s; using configured fallback of %s tokens",
            model_id,
            context_window,
        )

    if max_context is not None and context_window > max_context:
        if configured_window is not None:
            raise ValueError("Configured context_window exceeds max_context_window")
        context_window = max_context

    configured_limit = configured.get("auto_compact_token_limit")
    if configured_limit is None:
        configured_limit = metadata.get("auto_compact_token_limit")
    if configured_limit is None:
        configured_limit = os.environ.get("BEAR_MODEL_AUTO_COMPACT_TOKEN_LIMIT")
    auto_limit = (
        _positive_int(configured_limit, "auto_compact_token_limit")
        if configured_limit is not None
        else None
    )

    percent = configured.get("effective_context_window_percent")
    if percent is None:
        percent = os.environ.get(
            "BEAR_EFFECTIVE_CONTEXT_WINDOW_PERCENT",
            DEFAULT_EFFECTIVE_CONTEXT_WINDOW_PERCENT,
        )
    percent = _positive_int(percent, "effective_context_window_percent")
    if percent > 100:
        raise ValueError("effective_context_window_percent must be between 1 and 100")

    output_reserve = configured.get("output_reserve_tokens")
    if output_reserve is None:
        output_reserve = os.environ.get("BEAR_OUTPUT_RESERVE_TOKENS", "0")
    try:
        output_reserve = int(output_reserve)
    except (TypeError, ValueError) as exc:
        raise ValueError("output_reserve_tokens must be a non-negative integer") from exc
    if isinstance(output_reserve, bool) or output_reserve < 0:
        raise ValueError("output_reserve_tokens must be a non-negative integer")

    return ModelContextProfile(
        model_id=model_id,
        context_window=context_window,
        max_context_window=max_context,
        auto_compact_token_limit=auto_limit,
        effective_context_window_percent=percent,
        output_reserve_tokens=output_reserve,
        token_counter="approximate_with_usage_scaling",
        source=source,
    )


def apply_model_context_profile(model: Any, profile: ModelContextProfile) -> Any:
    """Expose the resolved input window to LangChain's overflow recovery logic."""
    existing = getattr(model, "profile", None)
    if isinstance(existing, dict) and existing.get("max_input_tokens") == profile.context_window:
        return model
    updated = dict(existing) if isinstance(existing, dict) else {}
    updated["max_input_tokens"] = profile.context_window
    copier = getattr(model, "model_copy", None)
    if callable(copier):
        return copier(update={"profile": updated})
    model.profile = updated
    return model


class ContextBudgetService:
    """Small facade used by Agent construction and per-model switch points."""

    @staticmethod
    def for_model(model: Any) -> ModelContextProfile:
        return resolve_model_context_profile(model)

    @staticmethod
    def apply(model: Any, profile: ModelContextProfile) -> Any:
        return apply_model_context_profile(model, profile)
