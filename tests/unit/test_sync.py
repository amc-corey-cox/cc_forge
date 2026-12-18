"""Tests for forge sync (Forgejo main → one GitHub PR), against real temp git repos."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import click
import pytest

from cc_forge import promote as promote_mod
from cc_forge.config import ForgeConfig


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(work: Path, name: str, content: str, msg: str) -> str:
    (work / name).write_text(content)
    _git(work, "add", name)
    _git(work, "commit", "-q", "-m", msg)
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path: Path, monkeypatch):
    """A work clone with a 'forgejo' remote (home) and an 'origin' remote (GitHub)."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    forgejo, github, work = tmp_path / "forgejo.git", tmp_path / "cc_forge.git", tmp_path / "work"
    for bare in (forgejo, github):
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "remote", "add", "forgejo", str(forgejo))
    _git(work, "remote", "add", "origin", str(github))
    _commit(work, "a.txt", "a\n", "Initial")
    _git(work, "push", "-q", "forgejo", "main")
    _git(work, "push", "-q", "origin", "main")
    monkeypatch.setattr(promote_mod.shutil, "which", lambda name: None)  # no gh
    return SimpleNamespace(work=work, github=github)


def _config() -> ForgeConfig:
    return ForgeConfig(forgejo_url="http://localhost:3000", forgejo_token="t",
                       github_owner="", github_repo="me/cc_forge", github_token="")


def _sync(r, **kw):
    out: list[str] = []
    url = promote_mod.sync_to_github(_config(), repo_path=str(r.work), echo=out.append, **kw)
    return url, "\n".join(out)


def _land_on_forgejo(r, name: str, msg: str) -> str:
    sha = _commit(r.work, name, msg + "\n", msg)
    _git(r.work, "push", "-q", "forgejo", "main")
    return sha


def _squash_merge(r, branch: str) -> None:
    """Simulate GitHub's squash-merge: same tree, fresh commit on top of main."""
    _git(r.work, "fetch", "-q", "origin")
    tree = _git(r.work, "rev-parse", f"origin/{branch}^{{tree}}")
    sha = _git(r.work, "commit-tree", tree, "-p", "origin/main", "-m", "Squashed")
    _git(r.work, "push", "-q", "origin", f"{sha}:refs/heads/main")


def _sync_branches(r) -> list[str]:
    out = _git(r.github, "for-each-ref", "--format=%(refname:short)", "refs/heads/forge-sync")
    return out.splitlines()


def test_nothing_to_sync(repos):
    url, out = _sync(repos)
    assert url is None
    assert "Nothing to sync" in out


def test_sync_pushes_one_commit_matching_forgejo_tree(repos):
    _land_on_forgejo(repos, "b.txt", "Add b")
    tip = _land_on_forgejo(repos, "c.txt", "Add c")

    url, out = _sync(repos)

    branch = f"forge-sync/{tip[:12]}"
    assert _sync_branches(repos) == [branch]
    assert url.startswith(f"https://github.com/me/cc_forge/compare/main...{branch}?")
    assert "gh not installed" in out
    head = f"refs/heads/{branch}"
    assert _git(repos.github, "rev-parse", f"{head}^{{tree}}") == \
        _git(repos.work, "rev-parse", "forgejo/main^{tree}")
    assert _git(repos.github, "rev-parse", f"{head}^") == \
        _git(repos.github, "rev-parse", "main")  # exactly one commit on top of GitHub main
    msg = _git(repos.github, "log", "-1", "--format=%B", head)
    assert "2 changes" in msg and "Add b" in msg and "Add c" in msg
    assert f"Forgejo-Sync: {tip}" in msg


def test_second_sync_lists_only_changes_since_last_squash(repos):
    _land_on_forgejo(repos, "b.txt", "Add b")
    tip = _land_on_forgejo(repos, "c.txt", "Add c")
    _sync(repos)
    _squash_merge(repos, f"forge-sync/{tip[:12]}")
    _land_on_forgejo(repos, "d.txt", "Add d")

    url, out = _sync(repos, dry_run=True)

    assert url is None
    assert "1 change)" in out and "Add d" in out
    assert "Add b" not in out


def test_dry_run_pushes_nothing(repos):
    _land_on_forgejo(repos, "b.txt", "Add b")
    url, out = _sync(repos, dry_run=True)
    assert url is None
    assert "[dry run]" in out and "Add b" in out
    assert _sync_branches(repos) == []


def test_refuses_when_github_has_changes_not_on_forgejo(repos):
    _commit(repos.work, "gh.txt", "x\n", "Direct GitHub commit")
    _git(repos.work, "push", "-q", "origin", "main")
    _git(repos.work, "reset", "-q", "--hard", "forgejo/main")
    _land_on_forgejo(repos, "b.txt", "Add b")

    with pytest.raises(click.ClickException, match="not on forgejo/main"):
        _sync(repos)


def test_refuses_while_earlier_sync_pr_is_open(repos, monkeypatch):
    _land_on_forgejo(repos, "b.txt", "Add b")
    monkeypatch.setattr(promote_mod.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(promote_mod, "_gh_env", lambda cfg: {})
    listing = [{"headRefName": "forge-sync/abc", "url": "https://github.com/me/cc_forge/pull/9"},
               {"headRefName": "feature/x", "url": "https://github.com/me/cc_forge/pull/8"}]
    monkeypatch.setattr(promote_mod, "_run_gh", lambda args, **kw: subprocess.CompletedProcess(
        args, 0, stdout=json.dumps(listing), stderr=""))

    with pytest.raises(click.ClickException, match="pull/9"):
        _sync(repos)
    assert _sync_branches(repos) == []


def test_creates_pr_with_gh_when_available(repos, monkeypatch):
    tip = _land_on_forgejo(repos, "b.txt", "Add b")
    calls = []

    def fake_gh(args, **kw):
        calls.append(args)
        stdout = "[]" if args[:2] == ["pr", "list"] else "https://github.com/me/cc_forge/pull/10\n"
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(promote_mod.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(promote_mod, "_gh_env", lambda cfg: {})
    monkeypatch.setattr(promote_mod, "_run_gh", fake_gh)

    url, _ = _sync(repos)

    assert url == "https://github.com/me/cc_forge/pull/10"
    create = calls[-1]
    assert create[:2] == ["pr", "create"]
    assert create[create.index("--head") + 1] == f"forge-sync/{tip[:12]}"
    assert create[create.index("--base") + 1] == "main"
