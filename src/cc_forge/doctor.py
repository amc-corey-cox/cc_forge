"""`forge doctor`: check configuration and infrastructure, with a fix for each problem.

Checks run in dependency order and later ones are skipped when what they need
is already broken (no point probing Forgejo's API if Docker is down), so the
first failure is the one to fix.
"""

from __future__ import annotations

import grp
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from cc_forge.config import _ENV_FILES, AGENT_MODEL_DEFAULT, ForgeConfig, load_config

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    hint: str = ""


def _env_file_value(path: Path, key: str) -> str | None:
    """*key*'s value in a KEY=VALUE file, or None if the file or key is absent."""
    if not path.is_file():
        return None
    for line in path.read_text().splitlines():
        k, sep, v = line.partition("=")
        if sep and k.strip() == key:
            return v.strip().strip("'\"")
    return None


def host_docker_gid() -> int | None:
    try:
        return grp.getgrnam("docker").gr_gid
    except KeyError:
        return None


def _check_config_files() -> list[Check]:
    checks = []
    found = [p for p in _ENV_FILES if p.is_file()]
    checks.append(Check("Config files", OK if found else WARN,
                        ", ".join(_tilde(p) for p in found) or "none found",
                        "" if found else "Run `forge setup`, or create ~/.config/forge/config.env."))
    for p in found:
        holds_secret = any(_env_file_value(p, k) for k in
                           ("FORGE_FORGEJO_TOKEN", "FORGE_GITHUB_TOKEN", "FORGE_AGENT_API_KEY"))
        mode = stat.S_IMODE(p.stat().st_mode)
        if holds_secret and mode & 0o077:
            checks.append(Check(f"Permissions of {_tilde(p)}", WARN,
                                f"mode {mode:o}: tokens readable by other users",
                                f"chmod 600 {_tilde(p)}"))
    return checks


def _tilde(p: Path) -> str:
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def _check_config(cfg: ForgeConfig) -> list[Check]:
    checks = [Check("Forgejo token", OK if cfg.forgejo_token else FAIL,
                    "set" if cfg.forgejo_token else "FORGE_FORGEJO_TOKEN is empty",
                    "" if cfg.forgejo_token else "Run `forge setup` to create one.")]
    compose = Path(cfg.compose_file)
    checks.append(Check("Compose file", OK if compose.is_file() else FAIL,
                        _tilde(compose) if cfg.compose_file else "not found",
                        "" if compose.is_file() else "Set FORGE_COMPOSE_FILE to docker/docker-compose.yml."))
    if cfg.github_repo or cfg.github_owner:
        try:
            cfg.resolve_github_repo("repo")
            checks.append(Check("GitHub destination", OK, cfg.github_repo or f"{cfg.github_owner}/<repo>"))
        except ValueError as e:
            checks.append(Check("GitHub destination", FAIL, str(e)))
    if compose.is_file():
        checks.append(_check_docker_gid(compose.parent / ".env"))
    return checks


def _check_docker_gid(env_file: Path) -> Check:
    configured = os.environ.get("FORGE_DOCKER_GID") or _env_file_value(env_file, "FORGE_DOCKER_GID")
    actual = host_docker_gid()
    if not configured:
        return Check("FORGE_DOCKER_GID", FAIL, f"not set in {_tilde(env_file)}",
                     "Run `forge setup` (it detects the gid), or set it from `getent group docker`.")
    if actual is not None and configured != str(actual):
        return Check("FORGE_DOCKER_GID", FAIL, f"{configured}, but the host docker group is {actual}",
                     f"Set FORGE_DOCKER_GID={actual} in {_tilde(env_file)}.")
    return Check("FORGE_DOCKER_GID", OK, configured)


def _check_docker(cfg: ForgeConfig) -> tuple[list[Check], bool]:
    from cc_forge.docker import _docker_client

    try:
        client = _docker_client()
        client.ping()
    except Exception as e:
        return [Check("Docker daemon", FAIL, str(e).splitlines()[0][:120],
                      "Start Docker and make sure your user is in the docker group.")], False
    checks = [Check("Docker daemon", OK, "reachable")]
    running = {c.name for c in client.containers.list()}
    for name, required in (("forge-forgejo", True), ("forge-ollama-proxy", True),
                           ("forge-runner", False)):
        up = name in running
        status = OK if up else (FAIL if required else WARN)
        checks.append(Check(f"Container {name}", status, "running" if up else "not running",
                            "" if up else "docker compose up -d (from docker/), or `forge setup`."))
    if "forge-runner" in running:
        registered = client.containers.get("forge-runner").exec_run(
            "test -f /data/.runner").exit_code == 0
        checks.append(Check("CI runner registration", OK if registered else WARN,
                            "registered" if registered else "not registered",
                            "" if registered else "Run `forge setup`."))
    try:
        client.images.get(cfg.agent_image)
        checks.append(Check("Agent image", OK, cfg.agent_image))
    except Exception:
        checks.append(Check("Agent image", WARN, f"{cfg.agent_image} not built",
                            "It's built on the first session (several minutes)."))
    return checks, "forge-forgejo" in running


def _check_forgejo(cfg: ForgeConfig) -> Check:
    from cc_forge.forgejo import ForgejoClient

    try:
        with ForgejoClient(cfg) as f:
            if not f.health_check():
                return Check("Forgejo API", FAIL, f"{cfg.forgejo_url} is not healthy")
            if not cfg.forgejo_token:
                return Check("Forgejo API", WARN, "reachable; no token to authenticate with")
            return Check("Forgejo API", OK, f"authenticated as {f.get_current_user()}")
    except Exception as e:
        return Check("Forgejo API", FAIL, str(e).splitlines()[0][:160],
                     "Check FORGE_FORGEJO_URL, and that the token hasn't been revoked.")


def _check_ollama(cfg: ForgeConfig) -> Check:
    from cc_forge.agents import bare_model_name
    from cc_forge.ollama import OllamaError, close_matches, has_model, list_models

    model = bare_model_name(cfg.agent_model or AGENT_MODEL_DEFAULT)
    try:
        available = list_models(cfg.ollama_cpu_url)
    except OllamaError as e:
        return Check("Ollama", FAIL, str(e).splitlines()[0][:160],
                     "Start Ollama (or only use --passthrough sessions).")
    if has_model(model, available):
        return Check("Ollama", OK, f"{len(available)} models; default {model} present")
    hint = close_matches(model, available)
    return Check("Ollama", FAIL, f"default model {model} not pulled",
                 f"ollama pull {model}" + (f" (or did you mean {hint[0]}?)" if hint else ""))


def _check_network(cfg: ForgeConfig) -> list[Check]:
    from cc_forge.docker import forge_network_targets, probe_from_forge_network

    try:
        results = probe_from_forge_network(cfg, forge_network_targets(cfg))
    except Exception as e:
        return [Check("forge-network connectivity", FAIL, str(e).splitlines()[0][:160])]
    hints = {
        "Ollama via host gateway (sessions)":
            "Ollama must listen beyond loopback for containers: OLLAMA_HOST=0.0.0.0 "
            "(see docs/LOCAL-OLLAMA-SETUP.md).",
        "Ollama via proxy (eval harness)": "docker compose up -d ollama-proxy",
    }
    return [Check(f"Network: {name}", OK if ok else FAIL,
                  "reachable" if ok else "unreachable", "" if ok else hints.get(name, ""))
            for name, ok in results.items()]


def run_checks(network: bool = True) -> list[Check]:
    """All checks, in order. *network* adds the from-a-container probe (a few seconds)."""
    checks = _check_config_files()
    try:
        cfg = load_config()
    except ValueError as e:
        return checks + [Check("Config values", FAIL, str(e))]
    checks += _check_config(cfg)
    docker_checks, forgejo_up = _check_docker(cfg)
    checks += docker_checks
    docker_ok = docker_checks[0].status == OK
    checks.append(_check_forgejo(cfg) if forgejo_up
                  else Check("Forgejo API", SKIP, "Forgejo container not running"))
    checks.append(_check_ollama(cfg))
    if network:
        agent_image = any(c.name == "Agent image" and c.status == OK for c in checks)
        if docker_ok and forgejo_up and agent_image:
            checks += _check_network(cfg)
        else:
            checks.append(Check("forge-network connectivity", SKIP,
                                "needs Docker, Forgejo and the agent image"))
    return checks
