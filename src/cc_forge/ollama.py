"""Minimal Ollama queries: which models are available on the configured server."""

from __future__ import annotations

import difflib

import httpx


class OllamaError(Exception):
    """Raised when the Ollama server can't be queried."""


def list_models(base_url: str, timeout: float = 5.0) -> list[str]:
    """Names of the models the Ollama server at *base_url* has pulled."""
    try:
        resp = httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=timeout)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        raise OllamaError(f"Ollama is not reachable at {base_url}: {e}") from e
    return sorted(m["name"] for m in resp.json().get("models", []))


def has_model(name: str, available: list[str]) -> bool:
    """True if *name* is available, treating a missing tag as ``:latest``."""
    wanted = name if ":" in name else f"{name}:latest"
    return name in available or wanted in available


def close_matches(name: str, available: list[str], n: int = 3) -> list[str]:
    """Up to *n* available names that look like *name* (for typo hints)."""
    stems = {m.removesuffix(":latest"): m for m in available}
    hits = difflib.get_close_matches(name, list(stems), n=n, cutoff=0.6)
    return [stems[h] for h in hits]
