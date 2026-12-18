"""Integration tests run against the real forge stack on this host.

They skip (rather than fail) wherever that stack isn't up — CI, a laptop without
Docker — so `pytest` stays green everywhere and these only bite where they mean
something. Run them explicitly with `pytest tests/integration`.
"""

from __future__ import annotations

import pytest


def _stack_problem() -> str | None:
    try:
        import docker
        client = docker.from_env()
        client.ping()
    except Exception as e:
        return f"Docker unavailable: {e}"
    try:
        client.networks.get("forge-network")
    except Exception:
        return "forge-network not found (forge stack not set up)"
    running = {c.name for c in client.containers.list()}
    for name in ("forge-forgejo", "forge-ollama-proxy"):
        if name not in running:
            return f"{name} not running"
    from cc_forge.config import load_config
    try:
        client.images.get(load_config().agent_image)
    except Exception:
        return "agent image not built"
    return None


@pytest.fixture(scope="session")
def forge_stack():
    problem = _stack_problem()
    if problem:
        pytest.skip(problem)
    from cc_forge.config import load_config
    return load_config()
