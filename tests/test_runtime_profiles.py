from __future__ import annotations

from pathlib import Path

import pytest

from onlime.cli import (
    _RUNTIME_PROFILE_FULL,
    _RUNTIME_PROFILE_LAPTOP_KAKAO,
    _RUNTIME_PROFILE_MACMINI_CORE,
    _normalize_runtime_profile,
    _profile_allows_connector,
    _profile_allows_task,
    _profile_enables_remote_ingest_server,
    _profile_needs_assistant_stack,
    _profile_pid_file,
    _profile_runs_engine,
)
from onlime.config import Settings, get_settings


def test_normalize_runtime_profile_defaults_to_full():
    assert _normalize_runtime_profile("") == _RUNTIME_PROFILE_FULL
    assert _normalize_runtime_profile("macmini-core") == _RUNTIME_PROFILE_MACMINI_CORE


def test_normalize_runtime_profile_rejects_unknown():
    with pytest.raises(ValueError):
        _normalize_runtime_profile("weird")


def test_laptop_kakao_profile_routes_to_collector_mode():
    profile = _RUNTIME_PROFILE_LAPTOP_KAKAO
    assert _profile_allows_task(profile, "remote_ingest_flush") is False
    assert _profile_allows_task(profile, "kakao_sync") is False
    assert _profile_allows_connector(profile, "telegram") is False
    assert _profile_needs_assistant_stack(profile) is False
    assert _profile_runs_engine(profile) is False
    assert _profile_enables_remote_ingest_server(profile) is False


def test_macmini_core_profile_blocks_kakao_sync_only():
    profile = _RUNTIME_PROFILE_MACMINI_CORE
    assert _profile_allows_task(profile, "kakao_sync") is False
    assert _profile_allows_task(profile, "scheduler") is True
    assert _profile_allows_connector(profile, "telegram") is True
    assert _profile_needs_assistant_stack(profile) is True
    assert _profile_runs_engine(profile) is True
    assert _profile_enables_remote_ingest_server(profile) is True


def test_profile_pid_file_uses_profile_namespace():
    settings = Settings()
    settings.state.dir = Path("/tmp/onlime-state")
    settings.runtime.profile = _RUNTIME_PROFILE_MACMINI_CORE
    assert _profile_pid_file(settings) == Path("/tmp/onlime-state/onlime-macmini_core.pid")


def test_runtime_profile_can_be_overridden_by_env(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("ONLIME_RUNTIME_PROFILE", _RUNTIME_PROFILE_LAPTOP_KAKAO)
    settings = get_settings()
    assert settings.runtime.profile == _RUNTIME_PROFILE_LAPTOP_KAKAO
    get_settings.cache_clear()
