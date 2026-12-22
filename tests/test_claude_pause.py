from __future__ import annotations

import time

import pytest

from mira.claude_code import pause
from mira.exceptions import UsageLimitError


class Settings:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.broken = False

    def get_setting(self, key):
        if self.broken:
            raise RuntimeError("db down")
        return self.values.get(key)

    def set_setting(self, key, value):
        if self.broken:
            raise RuntimeError("db down")
        self.values[key] = value


@pytest.fixture
def db(monkeypatch):
    settings = Settings()
    monkeypatch.setattr(pause, "_db", lambda: settings)
    monkeypatch.setattr(pause, "_memory", None)
    return settings


def test_set_get_clear(db):
    assert pause.get_pause() is None
    until = time.time() + 60
    pause.set_pause(until, "limit")
    assert "claude_pause" in db.values
    assert pause.get_pause() == (until, "limit")
    with pytest.raises(UsageLimitError) as error:
        pause.raise_if_paused()
    assert error.value.resets_at == until
    pause.clear_pause()
    assert pause.get_pause() is None
    pause.raise_if_paused()


def test_expired_and_shorter_pauses(db):
    pause.set_pause(time.time() - 1, "old")
    assert pause.get_pause() is None
    later = time.time() + 600
    pause.set_pause(later, "weekly")
    pause.set_pause(later - 300, "session")
    assert pause.get_pause().until == later


@pytest.mark.parametrize("broken", ["no db", "db errors"])
def test_memory_fallback(db, monkeypatch, broken):
    if broken == "no db":
        monkeypatch.setattr(pause, "_db", lambda: None)
    else:
        db.broken = True
    until = time.time() + 60
    pause.set_pause(until, "limit")
    assert pause.get_pause().until == until
    pause.clear_pause()
    assert pause.get_pause() is None


def test_real_settings_store(tmp_path, monkeypatch):
    from mira.dashboard.db import AppDatabase

    database = AppDatabase(f"sqlite:///{tmp_path / 'app.db'}", admin_password="x" * 16)
    monkeypatch.setattr(pause, "_db", lambda: database)
    monkeypatch.setattr(pause, "_memory", None)
    until = time.time() + 60
    pause.set_pause(until, "limit")
    assert pause.get_pause().until == until
    assert pause._memory is None


def test_raise_if_usage_limited_ignores_other_llms():
    class Plain:
        pass

    class Limited:
        usage_limit = UsageLimitError(resets_at=1.0, message="x")

    pause.raise_if_usage_limited(Plain(), None)
    with pytest.raises(UsageLimitError):
        pause.raise_if_usage_limited(Plain(), Limited())
