"""Session history: an append-only record of what each forge session did.

Each session writes a ``start`` event when its container launches and an ``end``
event when it's torn down. They share an ``id`` (the container name) and are
merged on read, so a session killed outright still shows up — with no end
recorded. Transcripts the agent left in its container are copied out before
cleanup into a per-session directory alongside the index.

Everything lives under ``$XDG_STATE_HOME/forge`` (default ``~/.local/state/forge``)
and never leaves the machine.
"""

from __future__ import annotations

import io
import json
import os
import tarfile
from datetime import datetime, timezone
from pathlib import Path

# Never copied out of a container, whatever directory they sit in.
_SECRET_NAMES = {".credentials.json", "auth.json"}


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "forge"


def _index() -> Path:
    return state_dir() / "sessions.jsonl"


def session_dir(session_id: str) -> Path:
    return state_dir() / "sessions" / session_id


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(event: str, session_id: str, **fields: object) -> None:
    """Append one event line. Small single writes with O_APPEND don't interleave."""
    _index().parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"event": event, "id": session_id, "at": now_iso(), **fields})
    with open(_index(), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_sessions() -> list[dict]:
    """Sessions newest first, each the merge of its start and end events.

    A session with no end event has ``ended_at`` None; unreadable lines are skipped.
    """
    if not _index().is_file():
        return []
    sessions: dict[str, dict] = {}
    for line in _index().read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
            sid = ev["id"]
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
        s = sessions.setdefault(sid, {"id": sid, "started_at": None, "ended_at": None})
        kind, at = ev.pop("event", None), ev.pop("at", None)
        s.update(ev)
        if kind == "start":
            s["started_at"] = at
        elif kind == "end":
            s["ended_at"] = at
    return sorted(sessions.values(), key=lambda s: s["started_at"] or "", reverse=True)


def find_session(prefix: str) -> dict | None:
    """The session whose id equals *prefix*, or the only one starting with it."""
    sessions = load_sessions()
    exact = [s for s in sessions if s["id"] == prefix]
    if exact:
        return exact[0]
    matches = [s for s in sessions if s["id"].startswith(prefix)]
    return matches[0] if len(matches) == 1 else None


def save_transcripts(container, paths: tuple[str, ...], dest: Path) -> list[str]:
    """Copy each existing container *path* into *dest*; return what was saved.

    Missing paths are skipped (an agent that never wrote a transcript is fine),
    as are credential files and anything that isn't a plain file or directory.
    """
    from docker.errors import NotFound

    saved = []
    for path in paths:
        try:
            bits, _ = container.get_archive(path)
        except NotFound:
            continue
        buf = io.BytesIO(b"".join(bits))
        with tarfile.open(fileobj=buf) as tar:
            members = [m for m in tar.getmembers()
                       if (m.isfile() or m.isdir())
                       and Path(m.name).name not in _SECRET_NAMES]
            if not any(m.isfile() for m in members):
                continue
            dest.mkdir(parents=True, exist_ok=True)
            tar.extractall(dest, members=members, filter="data")
        saved.append(path)
    return saved
