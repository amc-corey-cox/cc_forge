"""Docker container lifecycle management for CC Forge."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import click
import docker
from docker.errors import NotFound, ImageNotFound

from cc_forge.config import ForgeConfig

if TYPE_CHECKING:
    from cc_forge.agents import AgentAdapter

CONTAINER_PREFIX = "forge-agent-"
AGENT_IMAGE_LABEL = "forge.role=agent-image"


def _rewrite_url(url: str, docker_host: str) -> str:
    """Rewrite localhost/127.0.0.1 URLs to use a Docker network hostname."""
    for local in ("localhost", "127.0.0.1"):
        url = url.replace(f"://{local}:", f"://{docker_host}:")
        url = url.replace(f"://{local}/", f"://{docker_host}/")
        # Handle URLs ending without port or trailing slash
        if url.endswith(f"://{local}"):
            url = url.replace(f"://{local}", f"://{docker_host}")
    return url


def _internal_forgejo_url(url: str) -> str:
    """Point a Forgejo URL at the in-network container (``forge-forgejo:3000``).

    The agent reaches Forgejo only by that container name on forge-network,
    whatever host ROOT_URL / FORGE_FORGEJO_URL exposes to humans (localhost, a
    LAN hostname, ...). Preserves scheme, path, and query.
    """
    from urllib.parse import urlsplit, urlunsplit

    return urlunsplit(urlsplit(url)._replace(netloc="forge-forgejo:3000"))


def _docker_client() -> docker.DockerClient:
    return docker.from_env()


def new_container_name(repo_name: str) -> str:
    """A unique agent container name; also the session's id in forge history.

    Random suffix: two sessions started in the same second must not collide.
    """
    return f"{CONTAINER_PREFIX}{repo_name}-{int(time.time())}-{secrets.token_hex(2)}"


def ensure_infrastructure_running(config: ForgeConfig) -> None:
    """Start Forgejo + Ollama proxies via docker compose if not already running."""
    client = _docker_client()
    try:
        forgejo = client.containers.get("forge-forgejo")
        if forgejo.status == "running":
            return
    except NotFound:
        pass  # Container doesn't exist yet — need to start infrastructure

    compose_file = config.compose_file
    if not Path(compose_file).is_file():
        raise RuntimeError(f"Compose file not found: {compose_file}")

    subprocess.run(
        ["docker", "compose", "-f", compose_file, "up", "-d"],
        check=True,
    )

    # Wait for Forgejo to become reachable
    for _ in range(30):
        try:
            forgejo = client.containers.get("forge-forgejo")
            if forgejo.status == "running":
                return
        except NotFound:
            pass  # Container not created yet — keep waiting
        time.sleep(1)

    raise RuntimeError("Forgejo container did not start within 30 seconds")


def ensure_agent_image_built(config: ForgeConfig) -> str:
    """Build the agent image if it doesn't exist. Returns the image tag."""
    client = _docker_client()
    image_tag = config.agent_image

    try:
        client.images.get(image_tag)
        return image_tag
    except ImageNotFound:
        pass

    dockerfile_dir = Path(config.compose_file).parent
    dockerfile = dockerfile_dir / "Dockerfile.agent"
    if not dockerfile.is_file():
        raise RuntimeError(f"Dockerfile.agent not found in {dockerfile_dir}")

    click.echo(f"Building agent image {image_tag}...")
    client.images.build(
        path=str(dockerfile_dir),
        dockerfile="Dockerfile.agent",
        tag=image_tag,
        rm=True,
        # Lets `forge clean` find this image's dangling predecessors after a rebuild
        # without touching unrelated dangling images on the host.
        labels={"forge.role": "agent-image"},
    )
    return image_tag


AGENT_UID = 1000  # Matches Dockerfile: useradd -u 1000 agent


def _add_tar_file(tar, name: str, data: bytes, mode: int = 0o644) -> None:
    """Add a file to a tar archive owned by the agent user."""
    import io
    import tarfile as _tarfile

    info = _tarfile.TarInfo(name=name)
    info.size = len(data)
    info.uid = AGENT_UID
    info.gid = AGENT_UID
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


def _add_tar_dir(tar, name: str) -> None:
    """Add a directory entry to a tar archive owned by the agent user."""
    import tarfile as _tarfile

    info = _tarfile.TarInfo(name=name)
    info.type = _tarfile.DIRTYPE
    info.uid = AGENT_UID
    info.gid = AGENT_UID
    info.mode = 0o755
    tar.addfile(info)


def _inject_agent_instructions(container, config: ForgeConfig) -> None:
    """Inject forge's agent instructions into the container, for any harness.

    Canonical source is docker/AGENTS.md (CLAUDE.md symlinks to it). The instructions
    describe the forge environment, so they live in the agent's home — not the cloned
    repo — and are surfaced where each supported harness reads them:
      - ~/.claude/CLAUDE.md     (Claude)
      - ~/AGENTS.md             (canonical; the cross-harness convention)
      - ~/.aider.conf.yml       (aider reads AGENTS.md as a read-only context file)

    Any docker/commands/*.md are also injected to ~/.claude/commands/ so command-capable
    harnesses can run them (e.g. the /self-review and /complexity-audit steps AGENTS.md
    requires before opening a PR).
    """
    import io
    import tarfile

    docker_dir = Path(config.compose_file).parent
    agents_md = docker_dir / "AGENTS.md"
    if not agents_md.is_file():
        return
    data = agents_md.read_bytes()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _add_tar_dir(tar, ".claude/")
        _add_tar_file(tar, ".claude/CLAUDE.md", data)
        _add_tar_file(tar, "AGENTS.md", data)
        _add_tar_file(tar, ".aider.conf.yml", b"read:\n  - /home/agent/AGENTS.md\n")

        commands_dir = docker_dir / "commands"
        if commands_dir.is_dir():
            _add_tar_dir(tar, ".claude/commands/")
            for cmd in sorted(commands_dir.glob("*.md")):
                _add_tar_file(tar, f".claude/commands/{cmd.name}", cmd.read_bytes())
    buf.seek(0)
    container.put_archive("/home/agent", buf)


def _inject_git_credentials(container, config: ForgeConfig) -> None:
    """Inject git credentials into the container without exposing the token as an env var."""
    import io
    import tarfile
    from urllib.parse import quote, urlsplit

    if not config.forgejo_token or not config.forgejo_url:
        return

    forgejo_url = _internal_forgejo_url(config.forgejo_url)
    parts = urlsplit(forgejo_url)
    # git's store helper matches on scheme + host:port; drop any path/query.
    # Percent-encode the token so reserved chars (@ : /) don't corrupt the URL.
    token = quote(config.forgejo_token, safe="")
    cred_line = f"{parts.scheme}://forge-agent:{token}@{parts.netloc}\n"

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _add_tar_file(tar, ".git-credentials", cred_line.encode(), mode=0o600)
    buf.seek(0)
    container.put_archive("/home/agent", buf)


# Path the gh shim sources its credentials from. Must match the value in
# docker/gh-shim.sh. Documented as a constant so the producer and consumer of
# the file reference the same location.
SHIM_CREDENTIALS_PATH = "/home/agent/.config/forge-shim/credentials"


def _inject_shim_credentials(container, config: ForgeConfig) -> None:
    """Write the gh-shim credentials file into the container.

    The shim sources this file at startup. Tokens go into a 0600 file rather
    than env vars so they are not visible to `docker inspect` or sibling
    processes inside the container.
    """
    import io
    import shlex
    import tarfile

    # Each pair: (env var name the shim expects, config value to write)
    pairs: list[tuple[str, str]] = []
    if config.forgejo_url:
        pairs.append(("FORGEJO_URL", _internal_forgejo_url(config.forgejo_url)))
    if config.forgejo_token:
        pairs.append(("FORGEJO_TOKEN", config.forgejo_token))
    if config.github_token:
        pairs.append(("FORGE_GITHUB_TOKEN", config.github_token))
    if config.github_repo:
        pairs.append(("FORGE_GITHUB_REPO", config.github_repo))
    if config.github_owner:
        pairs.append(("FORGE_GITHUB_OWNER", config.github_owner))

    if not pairs:
        return

    lines = [f"{key}={shlex.quote(value)}\n" for key, value in pairs]
    content = "".join(lines).encode()

    # SHIM_CREDENTIALS_PATH = /home/agent/.config/forge-shim/credentials.
    # We need to create the .config and forge-shim directories, then the file.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _add_tar_dir(tar, ".config/")
        _add_tar_dir(tar, ".config/forge-shim/")
        _add_tar_file(tar, ".config/forge-shim/credentials", content, mode=0o600)
    buf.seek(0)
    container.put_archive("/home/agent", buf)


def run_agent_container(
    config: ForgeConfig,
    repo_url: str,
    branch: str,
    repo_name: str,
    agent: str,
    adapter: AgentAdapter,
    passthrough: bool = False,
    model: str = "",
    name: str = "",
) -> str:
    """Launch an agent container on forge-network. Returns container ID."""
    client = _docker_client()
    image_tag = ensure_agent_image_built(config)

    container_name = name or new_container_name(repo_name)

    # The agent reaches Forgejo only as forge-forgejo:3000 on forge-network,
    # regardless of the ROOT_URL the clone URL was built from.
    clone_url = _internal_forgejo_url(repo_url)

    # Tokens (Forgejo + GitHub) are injected via files, not env vars, so they
    # are not visible to `docker inspect`. See _inject_git_credentials and
    # _inject_shim_credentials.
    environment = {
        "REPO_URL": clone_url,
        "REPO_BRANCH": branch,
        "FORGE_AGENT": agent,
    }

    agent_env = adapter.container_env(config, passthrough)
    environment.update(agent_env)

    # Only expose host gateway when the adapter's env reaches the host
    # (e.g. local Ollama via host.docker.internal).
    needs_gateway = any("host.docker.internal" in v for v in agent_env.values())
    extra_hosts = {"host.docker.internal": "host-gateway"} if needs_gateway else {}

    container = client.containers.create(
        image_tag,
        name=container_name,
        network="forge-network",
        environment=environment,
        labels={
            "forge.role": "agent",
            "forge.repo": repo_name,
            "forge.agent": agent,
            "forge.model": "api" if passthrough else model,
            "forge.branch": branch,
            # The owning forge process; `forge clean` treats a running container
            # whose owner is gone (terminal killed, SIGKILL) as orphaned.
            "forge.pid": str(os.getpid()),
        },
        extra_hosts=extra_hosts or None,
        stdin_open=True,
        tty=True,
        mem_limit=config.agent_mem_limit,
        pids_limit=config.agent_pids_limit,
    )

    try:
        _inject_git_credentials(container, config)
        _inject_shim_credentials(container, config)
        adapter.inject_state(container, config, passthrough)
        # After the adapter state restore, so the canonical instructions always
        # win (restored state can carry a stale CLAUDE.md from a prior session).
        _inject_agent_instructions(container, config)
        container.start()
    except Exception:
        try:
            container.remove(force=True)
        except docker.errors.APIError:
            pass
        raise

    return container.id


def wait_for_ready(container_id: str, timeout: int = 60) -> None:
    """Wait for the entrypoint to finish cloning (repo dir exists)."""
    client = _docker_client()
    for _ in range(timeout):
        try:
            container = client.containers.get(container_id)
            if container.status in ("exited", "dead"):
                logs = container.logs().decode(errors="replace")
                raise RuntimeError(
                    f"Agent container exited (status: {container.status}).\n"
                    f"Container logs:\n{logs}"
                )
            if container.status == "running":
                result = container.exec_run("test -d /workspace/repo/.git")
                if result.exit_code == 0:
                    return
        except NotFound:
            raise RuntimeError("Agent container disappeared")
        time.sleep(1)
    # Include logs in timeout error for diagnosability
    try:
        container = client.containers.get(container_id)
        logs = container.logs().decode(errors="replace")
    except NotFound:
        logs = "(container not found)"
    raise RuntimeError(f"Timed out waiting for repo clone.\nContainer logs:\n{logs}")


def exec_agent(
    container_id: str,
    adapter: AgentAdapter,
    config: ForgeConfig,
    passthrough: bool = False,
) -> int:
    """Exec the agent interactively inside a running container. Returns exit code."""
    wait_for_ready(container_id)

    cmd = adapter.build_cmd(config, passthrough)

    docker_cmd = ["docker", "exec", "-w", "/workspace/repo"]
    if sys.stdin.isatty():
        docker_cmd += ["-it"]
    docker_cmd.append(container_id)
    docker_cmd += cmd

    result = subprocess.run(docker_cmd)
    return result.returncode


def cleanup_container(container_id: str) -> None:
    """Stop and remove a container."""
    client = _docker_client()
    try:
        container = client.containers.get(container_id)
        container.stop(timeout=5)
        container.remove()
    except NotFound:
        pass  # Already removed — nothing to clean up
    except docker.errors.APIError:
        pass  # Removal already in progress or other transient error


def stop_container(container_id: str) -> None:
    """Stop and remove a forge container."""
    cleanup_container(container_id)


def list_forge_containers(include_stopped: bool = False) -> list[dict]:
    """List forge agent containers (running only, unless *include_stopped*)."""
    client = _docker_client()
    containers = client.containers.list(
        all=include_stopped,
        filters={"label": "forge.role=agent"},
    )
    return [_describe(c) for c in containers]


def _describe(c) -> dict:
    labels = c.labels or {}
    pid = labels.get("forge.pid", "")
    return {
        "id": c.id,
        "name": c.name,
        "status": c.status,
        "repo": labels.get("forge.repo", "unknown"),
        "agent": labels.get("forge.agent", ""),
        "model": labels.get("forge.model", ""),
        "branch": labels.get("forge.branch", ""),
        "created": c.attrs.get("Created", ""),
        "orphaned": (c.status in ("running", "created") and pid.isdigit()
                     and not _pid_alive(int(pid))),
    }


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def stale_containers() -> list[dict]:
    """Forge agent containers that no session owns: stopped, dead, or orphaned."""
    return [
        c for c in list_forge_containers(include_stopped=True)
        if c["status"] in ("exited", "dead") or c["orphaned"]
    ]


def remove_container(container_id: str) -> None:
    """Force-remove a container (running or not)."""
    try:
        _docker_client().containers.get(container_id).remove(force=True)
    except NotFound:
        pass


def dangling_agent_images() -> list[dict]:
    """Untagged leftovers of earlier agent-image builds."""
    images = _docker_client().images.list(
        filters={"dangling": True, "label": AGENT_IMAGE_LABEL}
    )
    return [{"id": i.id, "size": i.attrs.get("Size", 0)} for i in images]


def remove_image(image_id: str) -> None:
    try:
        _docker_client().images.remove(image_id)
    except NotFound:
        pass


def forge_network_targets(config: ForgeConfig) -> dict[str, str]:
    """The URLs an agent container depends on, as seen from inside forge-network."""
    return {
        "Forgejo (clone path)": "http://forge-forgejo:3000/api/healthz",
        "Ollama via host gateway (sessions)":
            _rewrite_url(config.ollama_cpu_url, "host.docker.internal").rstrip("/") + "/api/tags",
        "Ollama via proxy (eval harness)": "http://forge-ollama-proxy:11434/api/tags",
    }


def probe_from_forge_network(config: ForgeConfig, urls: dict[str, str],
                             timeout: int = 5) -> dict[str, bool]:
    """GET each URL from a throwaway container on forge-network; True where it answered 2xx.

    Uses the agent image (it has curl) with the same host-gateway mapping agent
    sessions get, so a pass here means a real session can reach the same endpoints.
    """
    import shlex

    script = "; ".join(
        f"curl -sf -o /dev/null -m {timeout} {shlex.quote(u)} && echo OK {i} || echo FAIL {i}"
        for i, u in enumerate(urls.values())
    )
    out = _docker_client().containers.run(
        config.agent_image,
        entrypoint=["sh", "-c", script],
        network="forge-network",
        extra_hosts={"host.docker.internal": "host-gateway"},
        labels={"forge.role": "probe"},
        remove=True,
    ).decode(errors="replace")
    passed = {int(line.split()[1]) for line in out.splitlines() if line.startswith("OK ")}
    return {name: i in passed for i, name in enumerate(urls)}
