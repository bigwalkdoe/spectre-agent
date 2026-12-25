"""Tests for the ML fix engine command safety validation.

The engine lives outside the importable ``spectre`` package, so it is loaded
from its file path with the sibling ``providers`` module on ``sys.path``.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ENGINE_DIR = Path(__file__).resolve().parents[1] / "actions" / "ml-anomaly"
ENGINE_PATH = ENGINE_DIR / "ml_fix_engine.py"


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> ModuleType:
    mp = pytest.MonkeyPatch()
    mp.setenv("ML_LOG_DIR", str(tmp_path_factory.mktemp("ml-logs")))
    mp.setenv("AUDIT_LOG_DIR", str(tmp_path_factory.mktemp("audit-logs")))
    sys.path.insert(0, str(ENGINE_DIR))
    try:
        spec = importlib.util.spec_from_file_location("ml_fix_engine", ENGINE_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(ENGINE_DIR))
        mp.undo()
    return module


@pytest.mark.parametrize(
    "payload",
    [
        "echo ok; id",
        "echo ok && id",
        "echo ok || id",
        "echo ok | id",
        "echo ok > /tmp/out",
        "echo ok < /etc/passwd",
        "echo $(id)",
        "echo `id`",
        "echo ok\nid",
        "systemctl restart prometheus; id",
        "truncate -s 0 /tmp/x && id",
        "journalctl -u prometheus --no-pager | id",
    ],
)
def test_shell_operator_payloads_are_rejected(engine: ModuleType, payload: str) -> None:
    assert engine.command_is_allowed(payload) is False


def test_legitimate_commands_are_allowed(engine: ModuleType) -> None:
    assert engine.command_is_allowed("systemctl restart prometheus")
    assert engine.command_is_allowed("systemctl reload grafana")
    assert engine.command_is_allowed("docker restart redis-exporter")
    assert engine.command_is_allowed("logrotate -f /etc/logrotate.conf")
    assert engine.command_is_allowed("truncate -s 0 /var/log/app.log")
    assert engine.command_is_allowed("journalctl -u prometheus --no-pager")


def test_service_targets_must_be_allowlisted(engine: ModuleType) -> None:
    assert engine.command_is_allowed("systemctl restart evil") is False
    assert engine.command_is_allowed("systemctl stop prometheus") is False
    assert engine.command_is_allowed("systemctl restart prometheus extra") is False


def test_validate_plan_marks_injection_for_review(engine: ModuleType) -> None:
    plan = {
        "remediation_steps": [
            {"title": "inject", "command": "echo ok; id"},
            {"title": "restart", "command": "systemctl restart prometheus"},
        ]
    }
    steps = engine.validate_plan(plan)
    assert steps[0]["auto_applicable"] is False
    assert steps[1]["auto_applicable"] is True


def test_run_command_executes_argv_without_shell(engine: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, Any] = {}

    def fake_run(cmd: list[str] | str, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(engine.subprocess, "run", fake_run)

    outcome = engine.run_command("echo hello")

    assert calls["cmd"] == ["echo", "hello"]
    kwargs = calls["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs.get("shell", False) is False
    assert outcome["returncode"] == 0


def test_run_command_refuses_disallowed_command(engine: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:  # pragma: no cover - must never run
        raise AssertionError("disallowed command was executed")

    monkeypatch.setattr(engine.subprocess, "run", fake_run)

    outcome = engine.run_command("echo ok; id")
    assert outcome["returncode"] != 0
