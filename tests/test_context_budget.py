import json
from types import SimpleNamespace

import pytest

from backend.runtime.context_budget import (
    DEFAULT_FALLBACK_CONTEXT_WINDOW,
    resolve_model_context_profile,
)


def clear_profile_env(monkeypatch):
    for name in (
        'BEAR_MODEL_CONTEXT_PROFILES', 'BEAR_MODEL_CONTEXT_WINDOW',
        'BEAR_MODEL_CONTEXT_MODEL_ID', 'BEAR_MODEL_MAX_CONTEXT_WINDOW',
        'BEAR_MODEL_AUTO_COMPACT_TOKEN_LIMIT', 'BEAR_EFFECTIVE_CONTEXT_WINDOW_PERCENT',
        'BEAR_OUTPUT_RESERVE_TOKENS', 'BEAR_FALLBACK_CONTEXT_WINDOW', 'ANTHROPIC_MODEL',
    ):
        monkeypatch.delenv(name, raising=False)


def test_unknown_model_uses_marked_safe_fallback(monkeypatch):
    clear_profile_env(monkeypatch)
    profile = resolve_model_context_profile(SimpleNamespace(model='local-model', profile=None))
    assert profile.context_window == DEFAULT_FALLBACK_CONTEXT_WINDOW
    assert profile.compaction_limit == DEFAULT_FALLBACK_CONTEXT_WINDOW * 90 // 100
    assert profile.effective_input_budget == DEFAULT_FALLBACK_CONTEXT_WINDOW * 95 // 100
    assert profile.source == 'fallback'


def test_official_deepseek_profile_precedes_missing_model_metadata(monkeypatch):
    clear_profile_env(monkeypatch)
    profile = resolve_model_context_profile(
        SimpleNamespace(model='deepseek-flash', profile=None))
    assert profile.context_window == 1_048_576
    assert profile.max_context_window == 1_048_576
    assert profile.source == 'provider_model_catalog:deepseek-api-2026-11-17'


def test_profiles_are_resolved_per_model_and_threshold_is_capped(monkeypatch):
    clear_profile_env(monkeypatch)
    monkeypatch.setenv('BEAR_MODEL_CONTEXT_PROFILES', json.dumps({
        'model-128k': {'context_window': 128_000, 'auto_compact_token_limit': 200_000},
        'model-272k': {'context_window': 272_000},
    }))
    small = resolve_model_context_profile(SimpleNamespace(model='model-128k', profile=None))
    large = resolve_model_context_profile(SimpleNamespace(model='model-272k', profile=None))
    assert small.compaction_limit == 115_200
    assert large.compaction_limit == 244_800
    assert small.source == 'model_profile_config'


def test_single_model_override_is_bound_to_configured_model(monkeypatch):
    clear_profile_env(monkeypatch)
    monkeypatch.setenv('ANTHROPIC_MODEL', 'model-A')
    monkeypatch.setenv('BEAR_MODEL_CONTEXT_WINDOW', '128000')
    profile = resolve_model_context_profile(SimpleNamespace(model='model-B', profile=None))
    assert profile.source == 'fallback'
    assert profile.context_window == DEFAULT_FALLBACK_CONTEXT_WINDOW


def test_provider_metadata_and_max_window_are_used(monkeypatch):
    clear_profile_env(monkeypatch)
    model = SimpleNamespace(model='provider-model', profile={
        'max_input_tokens': 200_000, 'max_context_window': 250_000,
    })
    profile = resolve_model_context_profile(model)
    assert profile.context_window == 200_000
    assert profile.max_context_window == 250_000
    assert profile.source == 'model_metadata'


def test_configured_window_cannot_exceed_model_maximum(monkeypatch):
    clear_profile_env(monkeypatch)
    monkeypatch.setenv('BEAR_MODEL_CONTEXT_PROFILES', json.dumps({
        'provider-model': {'context_window': 300_000, 'max_context_window': 250_000},
    }))
    with pytest.raises(ValueError, match='exceeds max_context_window'):
        resolve_model_context_profile(SimpleNamespace(model='provider-model', profile=None))
