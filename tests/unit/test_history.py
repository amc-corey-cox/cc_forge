"""Tests for forge session history: the event log, transcripts, and session wiring."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from docker.errors import NotFound

from cc_forge import cli, history
from cc_forge import session as session_mod
from cc_forge.agents import ClaudeAdapter
from cc_forge.config import ForgeConfig


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state" / "forge"


# --- event log -----------------------------------------------------------------

def test_start_and_end_merge_newest_first():
    history.record("start", "s1", repo="a", agent="claude")
    history.record("start", "s2", repo="b", agent="aider")
    history.record("end", "s1", result="ok", exit_code=0)
    sessions = history.load_sessions()
    assert [s["id"] for s in sessions] in (["s2", "s1"], ["s1", "s2"])  # same-second starts
    s1 = next(s for s in sessions if s["id"] == "s1")
    assert s1["repo"] == "a" and s1["result"] == "ok" and s1["ended_at"]
    s2 = next(s for s in sessions if s["id"] == "s2")
    assert s2["ended_at"] is None  # killed outright, or still running


def test_corrupt_lines_are_skipped(state):
    history.record("start", "s1", repo="a")
    with open(state / "sessions.jsonl", "a") as f:
        f.write("{not json\n[]\n")
    assert [s["id"] for s in history.load_sessions()] == ["s1"]


def test_find_session_by_prefix():
    history.record("start", "forge-agent-x-1-aaaa")
    history.record("start", "forge-agent-x-1-bbbb")
    assert history.find_session("forge-agent-x-1-a")["id"] == "forge-agent-x-1-aaaa"
    assert history.find_session("forge-agent-x-1") is None  # ambiguous
    assert history.find_session("nope") is None


# --- transcripts ----------------------------------------------------------------

def _tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_save_transcripts_copies_files_and_drops_secrets(tmp_path):
    container = MagicMock()
    archives = {
        "/home/agent/.claude/projects": _tar({
            "projects/-workspace-repo/abc.jsonl": b'{"role":"user"}\n',
            "projects/.credentials.json": b"secret",
        }),
    }

    def get_archive(path):
        if path not in archives:
            raise NotFound("missing")
        return [archives[path]], {}

    container.get_archive.side_effect = get_archive
    dest = tmp_path / "out"
    saved = history.save_transcripts(
        container, ("/home/agent/.claude/projects", "/nope"), dest)

    assert saved == ["/home/agent/.claude/projects"]
    assert (dest / "projects/-workspace-repo/abc.jsonl").read_bytes() == b'{"role":"user"}\n'
    assert not (dest / "projects/.credentials.json").exists()


def test_save_transcripts_skips_empty_archives(tmp_path):
    container = MagicMock()
    container.get_archive.return_value = ([_tar({"auth.json": b"x"})], {})
    assert history.save_transcripts(container, ("/p",), tmp_path / "out") == []
    assert not (tmp_path / "out").exists()


# --- Forgejo activity ------------------------------------------------------------

def test_forgejo_activity_filters_by_session_start(monkeypatch):
    client = MagicMock()
    client.__enter__.return_value = client
    client.list_branches.return_value = [
        {"name": "main", "commit": {"timestamp": "2026-11-10T09:00:00Z"}},
        {"name": "agent/fix", "commit": {"timestamp": "2026-11-11T10:05:00+00:00"}},
    ]
    client.list_pull_requests.return_value = [
        {"number": 3, "title": "old", "html_url": "u3", "created_at": "2026-11-01T00:00:00Z"},
        {"number": 4, "title": "Fix", "html_url": "u4", "created_at": "2026-11-11T10:06:00Z"},
    ]
    monkeypatch.setattr(session_mod, "ForgejoClient", lambda cfg: client)
    act = session_mod._forgejo_activity(MagicMock(), "o", "r", "2026-11-11T10:00:00+00:00")
    assert act == {"branches": ["agent/fix"], "prs": [{"number": 4, "title": "Fix", "url": "u4"}]}


def test_forgejo_activity_unknown_when_unreachable(monkeypatch):
    def boom(cfg):
        raise ConnectionError("down")
    monkeypatch.setattr(session_mod, "ForgejoClient", boom)
    assert session_mod._forgejo_activity(MagicMock(), "o", "r", "2026-11-11T10:00:00+00:00") == \
        {"branches": None, "prs": None}


# --- start_session wiring --------------------------------------------------------

def _config() -> ForgeConfig:
    return ForgeConfig(forgejo_url="http://localhost:3000", forgejo_token="", agent_model="m",
                       github_token="", github_repo="", github_owner="")


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """start_session with every external dependency stubbed out."""
    forgejo = MagicMock()
    forgejo.__enter__.return_value = forgejo
    forgejo.health_check.return_value = True
    forgejo.get_current_user.return_value = "o"
    forgejo.repo_exists.return_value = True
    forgejo.get_repo_clone_url.return_value = "http://localhost:3000/o/r.git"
    forgejo.list_branches.return_value = []
    forgejo.list_pull_requests.return_value = []
    stubs = {
        "is_git_repo": lambda p: True, "get_repo_root": lambda p: tmp_path,
        "get_repo_name": lambda p: "r", "get_current_branch": lambda p: "main",
        "check_model_available": lambda cfg, m: None,
        "ensure_infrastructure_running": lambda cfg: None,
        "ForgejoClient": lambda cfg: forgejo, "has_remote": lambda *a: True,
        "get_remote_url": lambda *a: "u", "set_remote_url": lambda *a: None,
        "push_to_remote": lambda *a: None, "list_forge_containers": lambda: [],
        "stale_containers": lambda: [], "run_agent_container": lambda cfg, **kw: "cid",
        "cleanup_container": lambda cid: None,
        "_save_transcripts": lambda cid, adapter, sid: ["/home/agent/.claude/projects"],
    }
    for name, fn in stubs.items():
        monkeypatch.setattr(session_mod, name, fn)
    return monkeypatch


def _run(wired, exec_fn):
    wired.setattr(session_mod, "exec_agent", exec_fn)
    session_mod.start_session(_config(), repo_path=".", agent="claude", adapter=ClaudeAdapter())


def test_session_recorded_on_success(wired):
    _run(wired, lambda *a, **kw: 0)
    [s] = history.load_sessions()
    assert s["repo"] == "r" and s["agent"] == "claude" and s["model"] == "m"
    assert s["result"] == "ok" and s["exit_code"] == 0 and s["ended_at"]
    assert s["transcripts"] == ["/home/agent/.claude/projects"]
    assert s["branches"] == [] and s["prs"] == []


def test_session_recorded_on_error(wired):
    def fail(*a, **kw):
        raise RuntimeError("Timed out waiting for repo clone")
    with pytest.raises(RuntimeError):
        _run(wired, fail)
    [s] = history.load_sessions()
    assert s["result"] == "error" and "Timed out" in s["error"]


def test_session_recorded_on_signal(wired):
    def hup(*a, **kw):
        raise SystemExit(129)
    with pytest.raises(SystemExit):
        _run(wired, hup)
    [s] = history.load_sessions()
    assert s["result"] == "signal" and s["exit_code"] == 129


def test_container_launch_failure_still_ends_the_record(wired):
    def no_container(cfg, **kw):
        raise RuntimeError("image build failed")
    wired.setattr(session_mod, "run_agent_container", no_container)
    with pytest.raises(RuntimeError):
        session_mod.start_session(_config(), repo_path=".", agent="claude",
                                  adapter=ClaudeAdapter())
    [s] = history.load_sessions()
    assert s["result"] == "error" and "image build failed" in s["error"]


def test_history_write_failure_does_not_end_session(wired, monkeypatch):
    def readonly(*a, **kw):
        raise PermissionError("read-only")
    monkeypatch.setattr(history, "record", readonly)
    _run(wired, lambda *a, **kw: 0)  # no raise


# --- CLI ---------------------------------------------------------------------------

def test_history_list_and_detail():
    history.record("start", "forge-agent-r-1-abcd", repo="r", agent="claude", model="m",
                   branch="main", path="/x")
    history.record("end", "forge-agent-r-1-abcd", result="ok", exit_code=0,
                   branches=["agent/fix"], prs=[{"number": 4, "title": "Fix", "url": "u4"}],
                   transcripts=["/p"])
    history.record("start", "forge-agent-q-2-ffff", repo="q", agent="aider", model="m")

    out = CliRunner().invoke(cli.main, ["history"]).output
    assert "no end recorded" in out and "#4" in out

    out = CliRunner().invoke(cli.main, ["history", "--repo", "q"]).output
    assert "forge-agent-q" in out and "forge-agent-r" not in out

    out = CliRunner().invoke(cli.main, ["history", "forge-agent-r"]).output
    assert "agent/fix" in out and "#4 Fix" in out and "Transcript:" in out


def test_history_unknown_id():
    result = CliRunner().invoke(cli.main, ["history", "zzz"])
    assert result.exit_code != 0 and "No single session" in result.output
