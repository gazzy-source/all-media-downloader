"""Bug and security audit of 2026-11-29: one regression test (or a few) per finding."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# L5 ------------------------------------------------ health bind default
class TestHealthBind:
    def test_defaults_to_loopback(self, monkeypatch):
        monkeypatch.delenv("HEALTH_BIND", raising=False)
        health = _load_script("health_bind_default", "scripts/bot_health_server.py")
        assert health.HOST == "127.0.0.1"

    def test_env_override_still_wins(self, monkeypatch):
        monkeypatch.setenv("HEALTH_BIND", "172.18.0.1")
        health = _load_script("health_bind_env", "scripts/bot_health_server.py")
        assert health.HOST == "172.18.0.1"
