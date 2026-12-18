"""Agent adapter interface and registry for CC Forge.

Each adapter encapsulates the command, environment, and state management
for a specific agent harness (Claude Code, Aider, OpenCode). Adding a new
harness is a new adapter class plus a REGISTRY entry.
"""

from __future__ import annotations

import io
import json
import tarfile
from abc import ABC, abstractmethod
from pathlib import Path

import click

from cc_forge.config import AGENT_MODEL_DEFAULT, ForgeConfig
from cc_forge.docker import (
    _add_tar_dir,
    _add_tar_file,
    _docker_client,
    _rewrite_url,
)


def bare_model_name(model: str) -> str:
    """Drop an ``ollama/`` provider prefix: ``ollama/qwen3-coder-64k`` → ``qwen3-coder-64k``."""
    return model.removeprefix("ollama/")


class AgentAdapter(ABC):
    """Interface that each agent harness must implement."""

    supports_passthrough: bool = False
    # Container paths holding the agent's own record of the session; copied into
    # forge history before the container is removed. Missing paths are skipped.
    transcript_paths: tuple[str, ...] = ()

    def _model(self, config: ForgeConfig) -> str:
        """The configured Ollama model as a bare name (any ``ollama/`` prefix dropped).

        One spelling works for every harness: each adapter re-qualifies it in the
        form its CLI expects.
        """
        return bare_model_name(config.agent_model or AGENT_MODEL_DEFAULT)

    @abstractmethod
    def build_cmd(self, config: ForgeConfig, passthrough: bool) -> list[str]:
        """Build the shell command to launch the agent inside the container."""

    @abstractmethod
    def container_env(self, config: ForgeConfig, passthrough: bool) -> dict[str, str]:
        """Return environment variables for the agent container."""

    def inject_state(self, container, config: ForgeConfig, passthrough: bool) -> None:
        """Inject agent-specific state into the container before start."""

    def save_state(
        self, container_id: str, config: ForgeConfig, passthrough: bool
    ) -> None:
        """Save agent state from the container back to the host after session."""


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _ollama_environment(config: ForgeConfig) -> dict[str, str]:
    """Environment variables for local Ollama backend."""
    ollama_url = _rewrite_url(config.ollama_cpu_url, "host.docker.internal")
    return {
        "OLLAMA_HOST": ollama_url,
        "ANTHROPIC_AUTH_TOKEN": "ollama",
        "ANTHROPIC_BASE_URL": ollama_url,
        "DISABLE_PROMPT_CACHING": "true",
        "API_TIMEOUT_MS": "3600000",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_SKIP_UPDATE": "1",
        "MAX_THINKING_TOKENS": "0",
    }


# ---------------------------------------------------------------------------
# Claude adapter helpers
# ---------------------------------------------------------------------------


def _forge_claude_state_dir() -> Path:
    return Path.home() / ".config" / "forge" / "claude-state"


def _claude_credentials_path() -> Path:
    """Return the path to Claude OAuth credentials (saved state preferred, then host)."""
    for candidate in (
        _forge_claude_state_dir() / ".credentials.json",
        Path.home() / ".claude" / ".credentials.json",
    ):
        if candidate.is_symlink():
            raise RuntimeError(f"Refusing to use symlinked credentials: {candidate}")
        if candidate.is_file():
            return candidate
    raise RuntimeError(
        "Claude credentials not found.\n"
        "Either set FORGE_AGENT_API_KEY or run 'claude' locally to authenticate."
    )


def _claude_api_environment(config: ForgeConfig) -> dict[str, str]:
    """Environment variables for Claude API pass-through."""
    env = {
        # Override Dockerfile defaults that would route to Ollama
        "ANTHROPIC_BASE_URL": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        # Container agent can't write to npm global; skip auto-update
        "CLAUDE_CODE_SKIP_UPDATE": "1",
    }
    if config.agent_api_key:
        env["ANTHROPIC_API_KEY"] = config.agent_api_key
    return env


def _copy_claude_config(container, config: ForgeConfig) -> None:
    """Copy Claude config into the container.

    When FORGE_AGENT_API_KEY is set, only injects onboarding bypass.
    Otherwise, also injects OAuth credentials from host or saved state.
    """
    need_credentials = not config.agent_api_key

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _add_tar_dir(tar, ".claude/")

        if need_credentials:
            cred_path = _claude_credentials_path()
            state_dir = _forge_claude_state_dir()

            # Inject saved state as baseline (skip credentials — we'll add fresh ones)
            if state_dir.is_dir():
                for path in state_dir.rglob("*"):
                    rel = path.relative_to(state_dir)
                    if rel.name == ".credentials.json":
                        continue
                    arc_name = f".claude/{rel}"
                    if path.is_dir():
                        _add_tar_dir(tar, arc_name + "/")
                    else:
                        _add_tar_file(tar, arc_name, path.read_bytes())

            # Inject credentials once (saved-preferred, host fallback)
            _add_tar_file(
                tar,
                ".claude/.credentials.json",
                cred_path.read_bytes(),
                mode=0o600,
            )

        # $HOME/.claude.json — onboarding bypass + saved state
        # hasCompletedOnboarding lives here (NOT in settings.json)
        saved_claude_json = _forge_claude_state_dir() / ".claude.json"
        if saved_claude_json.is_file():
            _add_tar_file(
                tar, ".claude.json", saved_claude_json.read_bytes(), mode=0o600
            )
        else:
            _add_tar_file(
                tar, ".claude.json", b'{"hasCompletedOnboarding":true}', mode=0o600
            )
    buf.seek(0)

    container.put_archive("/home/agent", buf)


def _save_claude_credentials(container_id: str) -> None:
    """Save full Claude state from container back to host for reuse."""
    import shutil
    import tempfile

    import docker.errors
    from docker.errors import NotFound

    client = _docker_client()
    state_dir = _forge_claude_state_dir()
    _SKIP_PATTERNS = {"debug", "session-env", "file-history", "shell-snapshots"}

    try:
        container = client.containers.get(container_id)
    except NotFound:
        return

    try:
        bits, _ = container.get_archive("/home/agent/.claude/.")
    except docker.errors.APIError:
        click.echo("Warning: could not read Claude state from container.", err=True)
        return

    buf = io.BytesIO()
    for chunk in bits:
        buf.write(chunk)
    buf.seek(0)

    state_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=state_dir.parent, prefix="claude-state-tmp-"
    ) as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        with tarfile.open(fileobj=buf, mode="r") as tar:
            for member in tar.getmembers():
                parts = Path(member.name).parts
                if any(p in _SKIP_PATTERNS for p in parts):
                    continue
                if ".git" in parts:
                    continue
                tar.extract(member, tmp_dir, filter="data")

        extracted = tmp_dir / ".claude" if (tmp_dir / ".claude").exists() else tmp_dir
        if state_dir.exists():
            shutil.rmtree(state_dir)
        shutil.move(str(extracted), str(state_dir))

    state_dir.chmod(0o700)
    cred_file = state_dir / ".credentials.json"
    if cred_file.is_file():
        cred_file.chmod(0o600)

    # Also save ~/.claude.json (onboarding/account state)
    try:
        bits2, _ = container.get_archive("/home/agent/.claude.json")
    except docker.errors.APIError:
        return

    buf2 = io.BytesIO()
    for chunk in bits2:
        buf2.write(chunk)
    buf2.seek(0)
    with tarfile.open(fileobj=buf2, mode="r") as tar:
        for member in tar.getmembers():
            if member.isreg():
                f = tar.extractfile(member)
                if f:
                    state_dir.mkdir(parents=True, exist_ok=True)
                    target = state_dir / ".claude.json"
                    tmp = state_dir / ".claude.json.tmp"
                    tmp.write_bytes(f.read())
                    tmp.chmod(0o600)
                    tmp.replace(target)
                break


# ---------------------------------------------------------------------------
# OpenCode adapter helpers
# ---------------------------------------------------------------------------


def _opencode_config(config: ForgeConfig, qualified_model: str) -> bytes:
    """Build opencode.json: Ollama provider plus pre-approved permissions.

    OpenCode reads provider settings from this file rather than from env vars,
    so it has to be injected before the session starts.
    """
    ollama_url = _rewrite_url(config.ollama_cpu_url, "host.docker.internal")
    model = qualified_model.split("/", 1)[1]
    doc = {
        "model": qualified_model,
        # The image pins the version; don't let the TUI offer to replace it.
        "autoupdate": False,
        "permission": {"bash": "allow", "edit": "allow", "webfetch": "allow"},
        "provider": {
            "ollama": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Ollama",
                # OpenCode speaks the OpenAI-compatible API, not Anthropic's.
                "options": {"baseURL": f"{ollama_url}/v1"},
                "models": {model: {"name": model}},
            }
        },
    }
    return json.dumps(doc, indent=2).encode()


def _copy_opencode_config(container, config: ForgeConfig, qualified_model: str) -> None:
    """Inject opencode.json into the container before the agent starts."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        _add_tar_dir(tar, ".config/")
        _add_tar_dir(tar, ".config/opencode/")
        _add_tar_file(
            tar,
            ".config/opencode/opencode.json",
            _opencode_config(config, qualified_model),
        )
    buf.seek(0)
    container.put_archive("/home/agent", buf)


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


class ClaudeAdapter(AgentAdapter):
    """Adapter for Claude Code agent."""

    supports_passthrough = True
    transcript_paths = ("/home/agent/.claude/projects",)

    def build_cmd(self, config: ForgeConfig, passthrough: bool) -> list[str]:
        cmd = ["claude", "--dangerously-skip-permissions"]
        if not passthrough:
            cmd += ["--model", self._model(config)]
        return cmd

    def container_env(self, config: ForgeConfig, passthrough: bool) -> dict[str, str]:
        if passthrough:
            return _claude_api_environment(config)
        return _ollama_environment(config)

    def inject_state(
        self, container, config: ForgeConfig, passthrough: bool
    ) -> None:
        if passthrough:
            _copy_claude_config(container, config)

    def save_state(
        self, container_id: str, config: ForgeConfig, passthrough: bool
    ) -> None:
        if passthrough and not config.agent_api_key:
            try:
                _save_claude_credentials(container_id)
            except Exception as e:
                click.echo(f"Warning: failed to save Claude state: {e}", err=True)


class AiderAdapter(AgentAdapter):
    """Adapter for Aider agent."""

    supports_passthrough = False
    transcript_paths = ("/workspace/repo/.aider.chat.history.md",)

    def build_cmd(self, config: ForgeConfig, passthrough: bool) -> list[str]:
        # aider routes through litellm, which needs the provider prefix. A value
        # naming another provider (e.g. openai/...) is passed through untouched.
        model = config.agent_model or AGENT_MODEL_DEFAULT
        if "/" not in model:
            model = f"ollama/{model}"
        return ["aider", "--model", model]

    def container_env(self, config: ForgeConfig, passthrough: bool) -> dict[str, str]:
        env = _ollama_environment(config)
        # aider reaches Ollama through litellm, which reads OLLAMA_API_BASE and
        # ignores OLLAMA_HOST. Without this it falls back to localhost inside the
        # container and every request is refused.
        env["OLLAMA_API_BASE"] = env["OLLAMA_HOST"]
        return env


class OpenCodeAdapter(AgentAdapter):
    """Adapter for the OpenCode agent."""

    supports_passthrough = False
    transcript_paths = ("/home/agent/.local/share/opencode",)

    def _qualified_model(self, config: ForgeConfig) -> str:
        """Model as ``provider/model``, which is the form OpenCode expects.

        Tolerates an already-qualified name so a value copied from the aider
        convention doesn't become ``ollama/ollama/...``.  Rejects other
        providers: :meth:`inject_state` only configures ollama, so those would
        launch against a provider the config never defines.
        """
        model = config.agent_model or AGENT_MODEL_DEFAULT
        if "/" not in model:
            return f"ollama/{model}"
        provider = model.split("/", 1)[0]
        if provider != "ollama":
            raise click.ClickException(
                f"The opencode agent supports only the 'ollama' provider, "
                f"got '{model}'. Set the model to a bare name or 'ollama/<model>'."
            )
        return model

    def build_cmd(self, config: ForgeConfig, passthrough: bool) -> list[str]:
        # --auto approves permissions not explicitly denied, matching the
        # unattended posture the other adapters run with in the container.
        # The model comes from the injected config: OpenCode 2's interactive
        # command has no -m flag (only `opencode run` does).
        self._qualified_model(config)  # reject non-ollama providers up front
        return ["opencode", "--auto"]

    def container_env(self, config: ForgeConfig, passthrough: bool) -> dict[str, str]:
        return _ollama_environment(config)

    def inject_state(self, container, config: ForgeConfig, passthrough: bool) -> None:
        _copy_opencode_config(container, config, self._qualified_model(config))


REGISTRY: dict[str, AgentAdapter] = {
    "claude": ClaudeAdapter(),
    "aider": AiderAdapter(),
    "opencode": OpenCodeAdapter(),
}
