"""`forge setup`: first-time configuration of the forge stack (issue #98).

Every step detects whether it's already done and leaves it alone, so setup is
safe to re-run on a working install. It never replaces a working token and
never creates an admin when Forgejo already has users.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import click
import httpx

from cc_forge.config import ForgeConfig, load_config

USER_CONFIG = Path.home() / ".config" / "forge" / "config.env"
TOKEN_SCOPES = "read:user,write:repository,write:issue"
RUNNER_LABELS = "ubuntu-latest:docker://catthehacker/ubuntu:act-latest"
_KEY_LINE = re.compile(r"^\s*([A-Z_][A-Z0-9_]*)\s*=")


def set_env_value(path: Path, key: str, value: str, private: bool = False) -> None:
    """Set KEY=value in a dotenv file, replacing an existing line or appending one.

    *private* creates the file 0600 and tightens an existing one — for files
    that hold tokens.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.is_file() else []
    for i, line in enumerate(lines):
        m = _KEY_LINE.match(line)
        if m and m.group(1) == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    if private and not path.exists():
        path.touch(mode=0o600)
    path.write_text("\n".join(lines) + "\n")
    if private:
        path.chmod(0o600)


def _forgejo_cli(*args: str) -> subprocess.CompletedProcess:
    """Run Forgejo's admin CLI in its container (as `git`: it refuses to run as root)."""
    return subprocess.run(["docker", "exec", "-u", "git", "forge-forgejo", "forgejo", *args],
                          capture_output=True, text=True)


def _compose(compose_file: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "compose", "-f", compose_file, *args],
                          capture_output=True, text=True, check=check)


def _token_works(cfg: ForgeConfig) -> bool:
    if not cfg.forgejo_token:
        return False
    from cc_forge.forgejo import ForgejoClient
    try:
        with ForgejoClient(cfg) as f:
            f.get_current_user()
        return True
    except Exception:
        return False


def _wait_for_forgejo(url: str, timeout: int = 90) -> None:
    for _ in range(timeout):
        try:
            if httpx.get(f"{url.rstrip('/')}/api/healthz", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise click.ClickException(f"Forgejo did not become healthy at {url} within {timeout}s.")


def ensure_docker_gid(env_file: Path, echo=click.echo) -> None:
    from cc_forge.doctor import _env_file_value, host_docker_gid

    current = os.environ.get("FORGE_DOCKER_GID") or _env_file_value(env_file, "FORGE_DOCKER_GID")
    gid = host_docker_gid()
    if gid is None:
        raise click.ClickException("No 'docker' group on this host; is Docker installed?")
    if current == str(gid):
        echo(f"✓ FORGE_DOCKER_GID already set ({gid})")
        return
    set_env_value(env_file, "FORGE_DOCKER_GID", str(gid))
    echo(f"✓ Set FORGE_DOCKER_GID={gid} in {env_file}")


def _forgejo_running() -> bool:
    result = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", "forge-forgejo"],
                            capture_output=True, text=True)
    return result.stdout.strip() == "true"


def ensure_stack_running(cfg: ForgeConfig, echo=click.echo) -> None:
    # Leave a running stack alone: `compose up` would recreate containers whose
    # config drifted, restarting Forgejo under any live session.
    if _forgejo_running():
        _wait_for_forgejo(cfg.forgejo_url)
        echo("✓ Forge stack already running")
        return
    echo("… Starting the forge stack (docker compose up -d)")
    try:
        _compose(cfg.compose_file, "up", "-d")
    except subprocess.CalledProcessError as e:
        raise click.ClickException(f"docker compose up failed:\n{e.stderr.strip()}")
    _wait_for_forgejo(cfg.forgejo_url)
    echo("✓ Forgejo is up")


def _list_users() -> list[str]:
    result = _forgejo_cli("admin", "user", "list")
    if result.returncode != 0:
        raise click.ClickException(f"Could not list Forgejo users: {result.stderr.strip()}")
    rows = result.stdout.strip().splitlines()[1:]  # header: ID Username Email ...
    return [r.split()[1] for r in rows if len(r.split()) > 1]


def ensure_token(cfg: ForgeConfig, username: str | None, email: str | None,
                 echo=click.echo) -> None:
    if _token_works(cfg):
        echo("✓ Forgejo token already configured and working")
        return
    users = _list_users()
    if not users:
        username = username or "forge_admin"
        email = email or f"{username}@forge.local"
        result = _forgejo_cli("admin", "user", "create", "--admin", "--username", username,
                              "--email", email, "--random-password", "--must-change-password=false")
        if result.returncode != 0:
            raise click.ClickException(f"Could not create admin: {result.stderr.strip()}")
        m = re.search(r"generated random password is '([^']+)'", result.stdout)
        echo(f"✓ Created Forgejo admin '{username}'")
        if m:
            echo(f"  Web UI password (shown once — store it): {m.group(1)}")
        else:
            echo("  Set a web UI password with: docker exec -u git forge-forgejo "
                 f"forgejo admin user change-password -u {username} -p <password>")
    elif username is None:
        if len(users) != 1:
            raise click.ClickException(
                f"Forgejo has several users ({', '.join(users)}); pass --username to pick "
                "whose token to create.")
        username = users[0]
    elif username not in users:
        raise click.ClickException(f"Forgejo has no user '{username}' (users: {', '.join(users)}).")

    result = _forgejo_cli("admin", "user", "generate-access-token", "--username", username,
                          "--token-name", f"forge-cli-{int(time.time())}",
                          "--scopes", TOKEN_SCOPES, "--raw")
    token = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", token):
        raise click.ClickException(f"Could not create a token: {result.stderr.strip()}")
    set_env_value(USER_CONFIG, "FORGE_FORGEJO_TOKEN", token, private=True)
    echo(f"✓ Created a Forgejo token for '{username}' → {USER_CONFIG} (mode 600)")


def ensure_runner_registered(cfg: ForgeConfig, echo=click.echo) -> None:
    probe = subprocess.run(["docker", "exec", "forge-runner", "test", "-f", "/data/.runner"],
                           capture_output=True)
    if probe.returncode == 0:
        echo("✓ CI runner already registered")
        return
    result = _forgejo_cli("actions", "generate-runner-token")
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        raise click.ClickException(f"Could not get a runner token: {result.stderr.strip()}")
    try:
        _compose(cfg.compose_file, "run", "--rm", "--entrypoint", "forgejo-runner", "runner",
                 "register", "--no-interactive", "--instance", "http://forge-forgejo:3000",
                 "--token", token, "--name", "forge-runner", "--labels", RUNNER_LABELS)
        _compose(cfg.compose_file, "up", "-d", "runner")
    except subprocess.CalledProcessError as e:
        raise click.ClickException(f"Runner registration failed:\n{e.stderr.strip()}")
    echo("✓ Registered the CI runner")


def run_setup(username: str | None = None, email: str | None = None,
              echo=click.echo) -> None:
    cfg = load_config()
    if not Path(cfg.compose_file).is_file():
        raise click.ClickException(
            "Can't find docker/docker-compose.yml; set FORGE_COMPOSE_FILE to its path.")
    ensure_docker_gid(Path(cfg.compose_file).parent / ".env", echo)
    ensure_stack_running(cfg, echo)
    ensure_token(cfg, username, email, echo)
    ensure_runner_registered(load_config(), echo)  # reload: the token may be new
