"""
Green in Uptime Kuma must mean "the code on disk is the code running": after a
`git pull` without a restart the old bot keeps serving, so the health check
reports `restart_pending` (503) until the running commit matches the checkout.
"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.utils import version

ROOT = Path(__file__).resolve().parents[1]
A = "a" * 40
B = "b" * 40


def _git(tmp_path, head, refs=None, packed=None):
    g = tmp_path / ".git"
    (g / "refs" / "heads").mkdir(parents=True)
    (g / "HEAD").write_text(head + "\n")
    for name, sha in (refs or {}).items():
        (g / "refs" / "heads" / name).write_text(sha + "\n")
    if packed:
        (g / "packed-refs").write_text("# pack-refs with: peeled fully-peeled sorted\n" + packed)
    return tmp_path


class TestRepoCommit:
    def test_loose_ref(self, tmp_path):
        assert version.repo_commit(_git(tmp_path, "ref: refs/heads/main", {"main": A})) == A

    def test_packed_ref(self, tmp_path):
        root = _git(tmp_path, "ref: refs/heads/main", packed=f"{B} refs/heads/main\n")
        assert version.repo_commit(root) == B

    def test_detached_head(self, tmp_path):
        assert version.repo_commit(_git(tmp_path, A)) == A

    def test_no_checkout(self, tmp_path):
        assert version.repo_commit(tmp_path) is None

    def test_garbage_is_not_a_commit(self, tmp_path):
        assert version.repo_commit(_git(tmp_path, "not a sha")) is None


def test_heartbeat_records_the_running_commit(tmp_path, monkeypatch):
    from bot.services import heartbeat

    monkeypatch.setattr(heartbeat, "PATH", tmp_path / "heartbeat.json")
    monkeypatch.setattr(heartbeat, "RUNNING_COMMIT", A)
    heartbeat.write(True, 0, 0)
    assert json.loads((tmp_path / "heartbeat.json").read_text())["commit"] == A


def _health(monkeypatch, *, running, on_disk):
    spec = importlib.util.spec_from_file_location(
        "health_deploy", ROOT / "scripts" / "bot_health_server.py")
    health = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(health)
    hb = {"ts": time.time(), "polling": True}
    if running is not None:
        hb["commit"] = running
    monkeypatch.setattr(health, "service_active", lambda: True)
    monkeypatch.setattr(health, "pot_provider_up", lambda: True)
    monkeypatch.setattr(health, "proxy_up", lambda: True)
    monkeypatch.setattr(health, "heartbeat", lambda: hb)
    monkeypatch.setattr(health, "disk_commit", lambda: on_disk)
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: SimpleNamespace(free=10 << 30))
    return health.check()


def test_running_the_checked_out_commit_is_ok(monkeypatch):
    code, body = _health(monkeypatch, running=A, on_disk=A)
    assert code == 200 and body["status"] == "ok"
    assert body["commit"] == A[:7] and body["restart_pending"] is False


def test_pulled_but_not_restarted_is_not_green(monkeypatch):
    code, body = _health(monkeypatch, running=A, on_disk=B)
    assert code == 503 and body["status"] == "restart_pending"
    assert body["commit"] == A[:7] and body["on_disk"] == B[:7]


def test_bot_down_still_reports_down_first(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "health_down", ROOT / "scripts" / "bot_health_server.py")
    health = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(health)
    monkeypatch.setattr(health, "service_active", lambda: False)
    monkeypatch.setattr(health, "heartbeat", lambda: {"ts": time.time(), "commit": A})
    monkeypatch.setattr(health, "pot_provider_up", lambda: True)
    monkeypatch.setattr(health, "proxy_up", lambda: True)
    monkeypatch.setattr(health, "disk_commit", lambda: B)
    assert health.check()[1]["status"] == "down"


@pytest.mark.parametrize("running,on_disk", [(None, B), (A, None)])
def test_unknown_commit_never_turns_it_red(monkeypatch, running, on_disk):
    # An older bot that doesn't report its commit, or an unreadable checkout,
    # must not page anyone.
    code, body = _health(monkeypatch, running=running, on_disk=on_disk)
    assert code == 200 and body["restart_pending"] is False
