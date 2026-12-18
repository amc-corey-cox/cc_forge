"""Tests for forge setup (bootstrap) and forge doctor."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from cc_forge import bootstrap, cli, doctor
from cc_forge.config import ForgeConfig

TOKEN = "0123456789abcdef0123456789abcdef01234567"


def _config(**kw) -> ForgeConfig:
    defaults = dict(forgejo_url="http://localhost:3000", forgejo_token="", compose_file="",
                    github_token="", github_repo="", github_owner="")
    defaults.update(kw)
    return ForgeConfig(**defaults)


def _done(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr=stderr)


# --- dotenv editing ------------------------------------------------------------

def test_set_env_value_replaces_in_place(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# comment\nFORGE_FORGEJO_ROOT_URL=\nFORGE_DOCKER_GID=\nOTHER=1\n")
    bootstrap.set_env_value(f, "FORGE_DOCKER_GID", "983")
    assert f.read_text() == "# comment\nFORGE_FORGEJO_ROOT_URL=\nFORGE_DOCKER_GID=983\nOTHER=1\n"


def test_set_env_value_appends_and_creates_private(tmp_path):
    f = tmp_path / "forge" / "config.env"
    bootstrap.set_env_value(f, "FORGE_FORGEJO_TOKEN", TOKEN, private=True)
    assert f.read_text() == f"FORGE_FORGEJO_TOKEN={TOKEN}\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_set_env_value_tightens_existing_private_file(tmp_path):
    f = tmp_path / "config.env"
    f.write_text("FORGE_GITHUB_OWNER=me\n")
    f.chmod(0o664)
    bootstrap.set_env_value(f, "FORGE_FORGEJO_TOKEN", TOKEN, private=True)
    assert f.read_text() == f"FORGE_GITHUB_OWNER=me\nFORGE_FORGEJO_TOKEN={TOKEN}\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_env_file_value(tmp_path):
    f = tmp_path / ".env"
    f.write_text("A=1\nB='two'\n# C=3\n")
    assert doctor._env_file_value(f, "B") == "two"
    assert doctor._env_file_value(f, "C") is None
    assert doctor._env_file_value(tmp_path / "missing", "A") is None


# --- docker gid ------------------------------------------------------------------

def test_ensure_docker_gid_writes_detected_gid(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("FORGE_DOCKER_GID=\n")
    monkeypatch.setattr(doctor, "host_docker_gid", lambda: 983)
    out = []
    bootstrap.ensure_docker_gid(f, out.append)
    assert "FORGE_DOCKER_GID=983" in f.read_text()
    bootstrap.ensure_docker_gid(f, out.append)
    assert "already set" in out[-1]


@pytest.mark.parametrize("configured,actual,status", [
    ("983", 983, doctor.OK), ("", 983, doctor.FAIL), ("100", 983, doctor.FAIL),
])
def test_check_docker_gid(tmp_path, monkeypatch, configured, actual, status):
    f = tmp_path / ".env"
    f.write_text(f"FORGE_DOCKER_GID={configured}\n")
    monkeypatch.setattr(doctor, "host_docker_gid", lambda: actual)
    assert doctor._check_docker_gid(f).status == status


# --- token ---------------------------------------------------------------------------

@pytest.fixture
def user_config(tmp_path, monkeypatch):
    path = tmp_path / "config.env"
    monkeypatch.setattr(bootstrap, "USER_CONFIG", path)
    return path


def test_working_token_is_left_alone(monkeypatch, user_config):
    monkeypatch.setattr(bootstrap, "_token_works", lambda cfg: True)
    monkeypatch.setattr(bootstrap, "_forgejo_cli", lambda *a: pytest.fail("must not call Forgejo"))
    out = []
    bootstrap.ensure_token(_config(forgejo_token="t"), None, None, out.append)
    assert "already configured" in out[0] and not user_config.exists()


def test_fresh_install_creates_admin_and_token(monkeypatch, user_config):
    calls = []

    def cli_(*args):
        calls.append(args)
        if args[:3] == ("admin", "user", "list"):
            return _done("ID   Username  Email  IsActive IsAdmin 2FA\n")
        if args[:3] == ("admin", "user", "create"):
            return _done("generated random password is 's3cret'\nNew user 'forge_admin' has been successfully created!\n")
        return _done(TOKEN + "\n")

    monkeypatch.setattr(bootstrap, "_token_works", lambda cfg: False)
    monkeypatch.setattr(bootstrap, "_forgejo_cli", cli_)
    out = []
    bootstrap.ensure_token(_config(), None, None, out.append)

    create = calls[1]
    assert "--admin" in create and create[create.index("--username") + 1] == "forge_admin"
    token_call = calls[2]
    assert token_call[token_call.index("--scopes") + 1] == bootstrap.TOKEN_SCOPES
    assert user_config.read_text() == f"FORGE_FORGEJO_TOKEN={TOKEN}\n"
    assert any("s3cret" in line for line in out)


def test_existing_single_user_gets_a_token_without_creating_anyone(monkeypatch, user_config):
    calls = []

    def cli_(*args):
        calls.append(args)
        if args[:3] == ("admin", "user", "list"):
            return _done("ID Username Email IsActive IsAdmin 2FA\n1 cc_forge_admin a@b true true false\n")
        return _done(TOKEN)

    monkeypatch.setattr(bootstrap, "_token_works", lambda cfg: False)
    monkeypatch.setattr(bootstrap, "_forgejo_cli", cli_)
    bootstrap.ensure_token(_config(), None, None, lambda m: None)
    assert not any(c[:3] == ("admin", "user", "create") for c in calls)
    assert calls[-1][calls[-1].index("--username") + 1] == "cc_forge_admin"


def test_several_users_need_username(monkeypatch, user_config):
    monkeypatch.setattr(bootstrap, "_token_works", lambda cfg: False)
    monkeypatch.setattr(bootstrap, "_forgejo_cli", lambda *a: _done(
        "ID Username Email IsActive IsAdmin 2FA\n1 a x true true false\n2 b y true false false\n"))
    with pytest.raises(click.ClickException, match="--username"):
        bootstrap.ensure_token(_config(), None, None, lambda m: None)


def test_garbled_token_output_is_rejected(monkeypatch, user_config):
    def cli_(*args):
        if args[:3] == ("admin", "user", "list"):
            return _done("ID Username Email IsActive IsAdmin 2FA\n1 a x true true false\n")
        return _done("Access token was successfully created: ...")
    monkeypatch.setattr(bootstrap, "_token_works", lambda cfg: False)
    monkeypatch.setattr(bootstrap, "_forgejo_cli", cli_)
    with pytest.raises(click.ClickException, match="Could not create a token"):
        bootstrap.ensure_token(_config(), None, None, lambda m: None)
    assert not user_config.exists()


# --- stack and runner ---------------------------------------------------------------

def test_running_stack_is_not_recomposed(monkeypatch):
    monkeypatch.setattr(bootstrap, "_forgejo_running", lambda: True)
    monkeypatch.setattr(bootstrap, "_wait_for_forgejo", lambda url: None)
    monkeypatch.setattr(bootstrap, "_compose", lambda *a, **k: pytest.fail("must not compose up"))
    out = []
    bootstrap.ensure_stack_running(_config(compose_file="c.yml"), out.append)
    assert "already running" in out[0]


def test_runner_registration(monkeypatch):
    composed = []
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *a, **k: _done(rc=1))  # not registered
    monkeypatch.setattr(bootstrap, "_forgejo_cli", lambda *a: _done("RUNNERTOKEN\n"))
    monkeypatch.setattr(bootstrap, "_compose", lambda f, *a, **k: composed.append(a) or _done())
    bootstrap.ensure_runner_registered(_config(compose_file="c.yml"), lambda m: None)
    register = composed[0]
    assert "register" in register and register[register.index("--token") + 1] == "RUNNERTOKEN"
    assert composed[1] == ("up", "-d", "runner")


def test_registered_runner_is_left_alone(monkeypatch):
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *a, **k: _done(rc=0))
    monkeypatch.setattr(bootstrap, "_forgejo_cli", lambda *a: pytest.fail("must not call Forgejo"))
    out = []
    bootstrap.ensure_runner_registered(_config(compose_file="c.yml"), out.append)
    assert "already registered" in out[0]


# --- doctor --------------------------------------------------------------------------

def test_permission_warning_for_world_readable_tokens(tmp_path, monkeypatch):
    f = tmp_path / "config.env"
    f.write_text(f"FORGE_FORGEJO_TOKEN={TOKEN}\n")
    f.chmod(0o664)
    monkeypatch.setattr(doctor, "_ENV_FILES", [f])
    checks = doctor._check_config_files()
    assert any(c.status == doctor.WARN and "chmod 600" in c.hint for c in checks)
    f.chmod(0o600)
    assert all(c.status == doctor.OK for c in doctor._check_config_files())


def test_docker_down_skips_dependent_checks(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "_ENV_FILES", [])
    monkeypatch.setattr(doctor, "load_config", lambda: _config(forgejo_token="t"))
    monkeypatch.setattr(doctor, "_check_docker",
                        lambda cfg: ([doctor.Check("Docker daemon", doctor.FAIL, "down")], False))
    monkeypatch.setattr(doctor, "_check_ollama", lambda cfg: doctor.Check("Ollama", doctor.OK))
    checks = {c.name: c.status for c in doctor.run_checks()}
    assert checks["Forgejo API"] == doctor.SKIP
    assert checks["forge-network connectivity"] == doctor.SKIP


def test_bad_config_value_is_reported(monkeypatch):
    monkeypatch.setattr(doctor, "_ENV_FILES", [])

    def bad():
        raise ValueError("FORGE_AGENT_PIDS_LIMIT must be an integer, got 'lots'")
    monkeypatch.setattr(doctor, "load_config", bad)
    [check] = [c for c in doctor.run_checks() if c.name == "Config values"]
    assert check.status == doctor.FAIL and "PIDS_LIMIT" in check.detail


def test_doctor_cli_exit_code(monkeypatch):
    monkeypatch.setattr(doctor, "run_checks", lambda network=True: [
        doctor.Check("A", doctor.OK, "fine"),
        doctor.Check("B", doctor.FAIL, "broken", "fix it"),
    ])
    result = CliRunner().invoke(cli.main, ["doctor", "--quick"])
    assert result.exit_code == 1
    assert "→ fix it" in result.output and "1 problem(s)" in result.output
