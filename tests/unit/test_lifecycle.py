"""Tests for session lifecycle: model selection, status/clean, orphan detection, signals."""

from __future__ import annotations

import json
import os
import signal
from unittest.mock import MagicMock

import click
import httpx
import pytest
from click.testing import CliRunner

from cc_forge import cli, ollama
from cc_forge import docker as docker_mod
from cc_forge import session as session_mod
from cc_forge.agents import AiderAdapter, ClaudeAdapter, OpenCodeAdapter, _opencode_config
from cc_forge.config import ForgeConfig


def _config(**kw) -> ForgeConfig:
    defaults = dict(forgejo_url="http://localhost:3000", forgejo_token="t",
                    ollama_cpu_url="http://localhost:11434", agent_model="qwen3-coder-64k",
                    github_token="", github_repo="", github_owner="")
    defaults.update(kw)
    return ForgeConfig(**defaults)


# --- model names -------------------------------------------------------------

@pytest.mark.parametrize("configured", ["qwen3-coder-32k", "ollama/qwen3-coder-32k"])
def test_one_model_spelling_works_for_every_harness(configured):
    cfg = _config(agent_model=configured)
    assert ClaudeAdapter().build_cmd(cfg, False)[-1] == "qwen3-coder-32k"
    assert AiderAdapter().build_cmd(cfg, False) == ["aider", "--model", "ollama/qwen3-coder-32k"]
    # OpenCode 2 takes the model from its injected config, not the command line.
    opencode = OpenCodeAdapter()
    doc = json.loads(_opencode_config(cfg, opencode._qualified_model(cfg)))
    assert doc["model"] == "ollama/qwen3-coder-32k"


def test_aider_keeps_other_providers():
    cfg = _config(agent_model="openai/gpt-4o")
    assert AiderAdapter().build_cmd(cfg, False) == ["aider", "--model", "openai/gpt-4o"]


AVAILABLE = ["qwen3-coder-32k:latest", "qwen3-coder-64k:latest", "devstral:24b"]


@pytest.mark.parametrize("name,expected", [
    ("qwen3-coder-64k", True), ("qwen3-coder-64k:latest", True),
    ("devstral:24b", True), ("devstral", False), ("nope", False),
])
def test_has_model(name, expected):
    assert ollama.has_model(name, AVAILABLE) is expected


def test_close_matches_suggests_typo_fix():
    assert ollama.close_matches("qwen3-coder-46k", AVAILABLE)[0].startswith("qwen3-coder-")


def test_list_models_unreachable(monkeypatch):
    def boom(*a, **kw):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(ollama.httpx, "get", boom)
    with pytest.raises(ollama.OllamaError, match="not reachable"):
        ollama.list_models("http://localhost:11434")


def test_check_model_available_hints(monkeypatch):
    monkeypatch.setattr(session_mod, "list_models", lambda url: AVAILABLE)
    session_mod.check_model_available(_config(), "qwen3-coder-64k")  # no raise
    with pytest.raises(click.ClickException, match="Did you mean: qwen3-coder-"):
        session_mod.check_model_available(_config(), "qwen3-coder-46k")


def test_check_model_available_ollama_down(monkeypatch):
    def down(url):
        raise ollama.OllamaError("Ollama is not reachable at x")
    monkeypatch.setattr(session_mod, "list_models", down)
    with pytest.raises(click.ClickException, match="--passthrough"):
        session_mod.check_model_available(_config(), "qwen3-coder-64k")


def test_model_flag_rejected_with_passthrough():
    result = CliRunner().invoke(cli.main, ["run", "--passthrough", "--model", "x"])
    assert result.exit_code != 0
    assert "can't be combined with --passthrough" in result.output


def test_with_model_overrides_only_when_given():
    cfg = _config()
    assert cli._with_model(cfg, None) is cfg
    assert cli._with_model(cfg, "devstral:24b").agent_model == "devstral:24b"


# --- containers --------------------------------------------------------------

def _container(status="running", pid=None, **labels):
    c = MagicMock()
    c.id, c.name, c.status = f"id-{status}", f"forge-agent-x-{status}", status
    c.labels = {"forge.role": "agent", "forge.repo": "x", **labels}
    if pid is not None:
        c.labels["forge.pid"] = str(pid)
    c.attrs = {"Created": "2026-11-11T10:00:00.123456789Z"}
    return c


def _dead_pid() -> int:
    pid = 2 ** 22 - 1
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            pass
        pid -= 1


def _fake_client(monkeypatch, containers):
    client = MagicMock()
    client.containers.list.side_effect = lambda all=False, filters=None: [
        c for c in containers if all or c.status == "running"]
    monkeypatch.setattr(docker_mod, "_docker_client", lambda: client)
    return client


def test_orphan_detection(monkeypatch):
    live = _container("running", pid=os.getpid())
    orphan = _container("running", pid=_dead_pid())
    legacy = _container("running")  # started before forge.pid labels existed
    for c, name in ((live, "live"), (orphan, "orphan"), (legacy, "legacy")):
        c.name = name
    _fake_client(monkeypatch, [live, orphan, legacy])
    flags = {c["name"]: c["orphaned"] for c in docker_mod.list_forge_containers()}
    assert flags == {"live": False, "orphan": True, "legacy": False}


def test_stale_containers(monkeypatch):
    live = _container("running", pid=os.getpid())
    exited = _container("exited", pid=os.getpid())
    orphan = _container("running", pid=_dead_pid())
    setting_up = _container("created", pid=os.getpid())
    _fake_client(monkeypatch, [live, exited, orphan, setting_up])
    ids = {c["id"] for c in docker_mod.stale_containers()}
    assert ids == {exited.id, orphan.id}


def test_run_agent_container_labels_and_unique_names(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(docker_mod, "_docker_client", lambda: client)
    monkeypatch.setattr(docker_mod, "ensure_agent_image_built", lambda cfg: "img")
    for name in ("_inject_git_credentials", "_inject_shim_credentials",
                 "_inject_agent_instructions"):
        monkeypatch.setattr(docker_mod, name, lambda *a: None)
    monkeypatch.setattr(docker_mod.time, "time", lambda: 1000)  # same second

    for _ in range(2):
        docker_mod.run_agent_container(_config(), "http://localhost:3000/o/x.git", "main",
                                       "x", "claude", ClaudeAdapter(), model="qwen3-coder-64k")

    calls = client.containers.create.call_args_list
    names = {c.kwargs["name"] for c in calls}
    assert len(names) == 2
    labels = calls[0].kwargs["labels"]
    assert labels["forge.model"] == "qwen3-coder-64k"
    assert labels["forge.branch"] == "main"
    assert labels["forge.pid"] == str(os.getpid())


# --- CLI ----------------------------------------------------------------------

def test_status_all_shows_orphaned(monkeypatch):
    rows = [dict(id="1", name="forge-agent-x-1", status="running", repo="x", agent="claude",
                 model="qwen3-coder-64k", branch="main", created="", orphaned=True)]
    monkeypatch.setattr(docker_mod, "list_forge_containers", lambda include_stopped=False: rows)
    out = CliRunner().invoke(cli.main, ["status", "--all"]).output
    assert "orphaned" in out and "qwen3-coder-64k" in out


def test_clean_is_a_dry_run_by_default(monkeypatch):
    removed = []
    monkeypatch.setattr(docker_mod, "stale_containers", lambda: [dict(
        id="1", name="forge-agent-x-1", status="exited", repo="x", agent="", model="",
        branch="", created="", orphaned=False)])
    monkeypatch.setattr(docker_mod, "dangling_agent_images", lambda: [{"id": "sha", "size": 2e9}])
    monkeypatch.setattr(docker_mod, "remove_container", removed.append)
    monkeypatch.setattr(docker_mod, "remove_image", removed.append)

    out = CliRunner().invoke(cli.main, ["clean"]).output
    assert "Dry run" in out and "2.0 GB" in out and removed == []

    out = CliRunner().invoke(cli.main, ["clean", "--apply"]).output
    assert removed == ["1", "sha"]
    assert "Removed 1 container(s) and 1 image(s)" in out


@pytest.mark.parametrize("created,expected", [("garbage", "?"), ("", "?")])
def test_age_tolerates_bad_timestamps(created, expected):
    assert cli._age(created) == expected


# --- signals -----------------------------------------------------------------

def test_sigterm_becomes_system_exit_and_handlers_are_restored():
    before = signal.getsignal(signal.SIGTERM)
    cleaned = []
    with pytest.raises(SystemExit) as exc:
        with session_mod._signals_as_exit():
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            finally:
                cleaned.append(True)
    assert exc.value.code == 128 + signal.SIGTERM
    assert cleaned == [True]
    assert signal.getsignal(signal.SIGTERM) is before
