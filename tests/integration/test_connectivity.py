"""What an agent container can reach from forge-network (issue #33)."""

from __future__ import annotations

import json

import pytest

from cc_forge.docker import _docker_client, forge_network_targets, probe_from_forge_network
from cc_forge.ollama import list_models

pytestmark = pytest.mark.integration


def test_every_agent_dependency_is_reachable(forge_stack):
    results = probe_from_forge_network(forge_stack, forge_network_targets(forge_stack))
    assert results and all(results.values()), results


def test_proxy_forwards_to_the_same_ollama_as_the_host(forge_stack):
    """socat must forward to the host's Ollama, not just accept connections."""
    body = _docker_client().containers.run(
        forge_stack.agent_image,
        entrypoint=["curl", "-sf", "-m", "10", "http://forge-ollama-proxy:11434/api/tags"],
        network="forge-network",
        labels={"forge.role": "probe"},
        remove=True,
    )
    via_proxy = sorted(m["name"] for m in json.loads(body)["models"])
    assert via_proxy == list_models(forge_stack.ollama_cpu_url)


def test_unreachable_target_reports_false(forge_stack):
    results = probe_from_forge_network(
        forge_stack, {"nothing here": "http://forge-no-such-host:1/"}, timeout=2)
    assert results == {"nothing here": False}
