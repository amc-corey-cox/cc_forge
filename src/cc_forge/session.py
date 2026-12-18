"""Orchestrates a forge session: infrastructure → Forgejo → agent container."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import signal
import tarfile
import tempfile
from pathlib import Path

import click

from cc_forge.agents import AgentAdapter
from cc_forge.config import ForgeConfig
from cc_forge.docker import (
    cleanup_container,
    ensure_infrastructure_running,
    exec_agent,
    _docker_client,
    list_forge_containers,
    new_container_name,
    run_agent_container,
    stale_containers,
)
from cc_forge import history
from cc_forge.ollama import OllamaError, close_matches, has_model, list_models

from cc_forge.forgejo import ForgejoClient
from cc_forge.git import (
    GitError,
    add_all,
    add_remote,
    archive_ref,
    commit,
    fetch_remote,
    get_current_branch,
    get_remote_url,
    get_repo_name,
    get_repo_root,
    has_remote,
    init_repo,
    is_git_repo,
    list_tree,
    push_to_remote,
    set_remote_url,
)


_LOCAL_REPOS_DIR = Path.home() / ".config" / "forge" / "local-repos"


def _managed_repo_path(source: Path) -> Path:
    """Where the managed repo for *source* lives.

    Deterministic name from the full path so two directories with the same
    basename (e.g. ``~/work/docs`` and ``~/personal/docs``) don't collide.
    """
    path_hash = hashlib.sha256(str(source).encode()).hexdigest()[:8]
    return _LOCAL_REPOS_DIR / f"{source.name}-{path_hash}"


def _display_path(path: Path) -> str:
    """Render *path* with ``$HOME`` collapsed to ``~`` so logs carry no username."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def _skip_reason(path: Path) -> str | None:
    """Why *path* is kept out of the managed repo, or None to copy it.

    Symlinks are dropped rather than followed: this command exists for files
    that must not leave the machine, and a link can resolve outside the source
    tree entirely.
    """
    if path.name.startswith("."):
        return "hidden"
    if path.is_symlink():
        return "symlink"
    # Present but not ours to read -- e.g. lost+found at the root of a mounted
    # volume. Checked up front so the copy doesn't die partway through.
    needed = os.R_OK | (os.X_OK if path.is_dir() else 0)
    if not os.access(path, needed):
        return "unreadable"
    return None


def _format_skipped(names: list[str], limit: int = 5) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" (+{len(names) - limit} more)" if len(names) > limit else "")


def _warn_skipped(source: Path, skipped: list[tuple[Path, str]]) -> None:
    """Report what wasn't copied -- silently dropping a user's files is worse."""

    def named(reason: str) -> list[str]:
        return sorted(
            p.relative_to(source).as_posix() for p, r in skipped if r == reason
        )

    hidden, links, unreadable = named("hidden"), named("symlink"), named("unreadable")

    # Unreadable entries come first and say more: hidden and symlink skips are
    # policy, but this one is an accident of permissions and might be something
    # the user wanted.
    if unreadable:
        click.echo(
            f"WARNING: skipped {len(unreadable)} unreadable entr"
            f"{'y' if len(unreadable) == 1 else 'ies'}: "
            f"{_format_skipped(unreadable)}",
            err=True,
        )
        click.echo(
            "  These could not be read and are absent from the session. If any "
            "of them matter, fix permissions and re-run.",
            err=True,
        )
    if hidden:
        click.echo(
            f"Skipped {len(hidden)} hidden entr{'y' if len(hidden) == 1 else 'ies'}: "
            f"{_format_skipped(hidden)}",
            err=True,
        )
        click.echo(
            "  'forge local' is for directories of loose files -- git repos and "
            "system directories aren't supported.",
            err=True,
        )
    if links:
        click.echo(
            f"Skipped {len(links)} symlink{'' if len(links) == 1 else 's'}: "
            f"{_format_skipped(links)}",
            err=True,
        )


def prepare_local_directory(source: Path) -> Path:
    """Turn a directory of loose files into a git repo for forge.

    Creates (or updates) a managed repo under
    ``~/.config/forge/local-repos/<name>-<hash>``, copies the source files into
    it, and commits any changes.  Returns the repo path.

    Hidden entries, symlinks, and anything unreadable are not copied; all are
    reported.  This is for directories of loose files -- not git repos or
    system directories.
    """
    if not source.is_dir():
        raise click.ClickException(f"Not a directory: {_display_path(source)}")

    repo_dir = _managed_repo_path(source)
    repo_dir.mkdir(parents=True, exist_ok=True)

    if not is_git_repo(repo_dir):
        init_repo(repo_dir)
        click.echo(f"Initialized local repo at {_display_path(repo_dir)}")

    # Clear everything except .git, so the repo ends up matching the source
    # exactly -- anything else lingering here would still be committed by
    # add_all() on the next run.
    for item in repo_dir.iterdir():
        if item.name == ".git":
            continue
        # Symlinks first: is_dir() follows them and rmtree() refuses them.
        # Everything that isn't a real directory (files, FIFOs, sockets) unlinks.
        if item.is_symlink() or not item.is_dir():
            item.unlink()
        else:
            shutil.rmtree(item)

    # Copy source files into the repo (exclusions apply at every level, not
    # just the top).
    skipped: list[tuple[Path, str]] = []

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        base = Path(dirpath)
        reasons = {name: _skip_reason(base / name) for name in names}
        dropped = {name for name, reason in reasons.items() if reason}
        skipped.extend((base / name, reasons[name]) for name in dropped)
        return dropped

    for item in source.iterdir():
        reason = _skip_reason(item)
        if reason:
            skipped.append((item, reason))
            continue
        dest = repo_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dest, ignore=_ignore)
        else:
            shutil.copy2(item, dest)

    if skipped:
        _warn_skipped(source, skipped)

    add_all(repo_dir)
    commit(repo_dir, "Update from local directory")

    return repo_dir


def pull_local_directory(
    source: Path, target: Path, branch: str | None = None
) -> Path:
    """Extract a ``forge local`` session's results into *target*.

    *target* must be empty or not exist: the agent's output is written fresh
    rather than merged over the source, so nothing of the user's can be
    clobbered and the merge stays their decision.  Returns *target*.
    """
    repo_dir = _managed_repo_path(source)
    if not is_git_repo(repo_dir):
        raise click.ClickException(
            f"No forge local session found for {_display_path(source)}.\n"
            f"Expected a managed repo at {_display_path(repo_dir)}."
        )

    # Writing anywhere inside the source would break the promise that the
    # source is never touched -- and the output would be picked up as input by
    # the next session, compounding itself.
    #
    # Compared resolved, so a target that merely *points* into the source is
    # caught too. Only the comparison resolves: _managed_repo_path() hashes the
    # path as given, and resolving there would remap existing sessions.
    real_target, real_source = target.resolve(), source.resolve()
    if real_target == real_source or real_target.is_relative_to(real_source):
        raise click.ClickException(
            f"{_display_path(target)} is inside {_display_path(source)}.\n"
            "Pull into a directory outside the source tree."
        )

    if target.exists():
        if not target.is_dir():
            raise click.ClickException(f"Not a directory: {_display_path(target)}")
        if any(target.iterdir()):
            raise click.ClickException(
                f"{_display_path(target)} is not empty.\n"
                "Pull into a new or empty directory, then merge the results "
                "yourself -- forge won't write over existing files."
            )
    else:
        target.mkdir(parents=True)

    branch = branch or get_current_branch(repo_dir)
    click.echo(f"Fetching {branch} from Forgejo...")
    try:
        fetch_remote(repo_dir, "forgejo")
    except GitError as e:
        raise click.ClickException(f"Could not fetch from Forgejo: {e}")

    ref = f"forgejo/{branch}"
    try:
        _extract_ref(repo_dir, ref, target)
    except GitError as e:
        raise click.ClickException(
            f"Could not read {ref}: {e}\n"
            "Use --branch if the agent worked on a different branch."
        )
    except (tarfile.TarError, OSError) as e:
        # Reading the ref succeeded; writing the output didn't. Different
        # cause, different remedy -- don't blame the branch for a disk error.
        raise click.ClickException(
            f"Could not write the session's files to "
            f"{_display_path(target)}: {e}"
        )

    pulled = sorted(
        p.relative_to(target).as_posix()
        for p in target.rglob("*")
        if p.is_file()
    )
    click.echo(f"Pulled {len(pulled)} file(s) into {_display_path(target)}")

    # Report what the agent removed. We never delete from the source -- the
    # user's copy is the only one that matters -- but they should know.
    #
    # The baseline is the managed repo's HEAD: exactly the snapshot that was
    # pushed for the agent to work from. Comparing against the live source
    # instead would report anything the user added since as agent-deleted.
    baseline = set(list_tree(repo_dir))
    removed = sorted(baseline - set(pulled))
    if removed:
        click.echo(
            f"Note: {len(removed)} file(s) present in the source are absent from "
            f"the session's output: {_format_skipped(removed)}",
            err=True,
        )
        click.echo("  Your copies are untouched.", err=True)

    return target


def _extract_ref(repo_dir: Path, ref: str, target: Path) -> None:
    """Write the tree at *ref* into *target* without disturbing the repo."""
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "tree.tar"
        archive_ref(repo_dir, ref, archive)
        with tarfile.open(archive) as tar:
            tar.extractall(target, filter="data")


@contextlib.contextmanager
def _signals_as_exit():
    """Turn SIGHUP/SIGTERM into SystemExit so ``finally`` cleanup still runs.

    Without this, closing the terminal (SIGHUP) or a plain ``kill`` ends the
    forge process outright and leaves the agent container running.
    """
    def _exit(signum, frame):
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, _exit) for sig in (signal.SIGHUP, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def check_model_available(config: ForgeConfig, model: str) -> None:
    """Fail fast, before any container starts, if Ollama doesn't have *model*."""
    try:
        available = list_models(config.ollama_cpu_url)
    except OllamaError as e:
        raise click.ClickException(f"{e}\nStart Ollama, or use --passthrough.")
    if has_model(model, available):
        return
    hint = close_matches(model, available)
    msg = f"Model '{model}' is not available in Ollama at {config.ollama_cpu_url}."
    if hint:
        msg += f" Did you mean: {', '.join(hint)}?"
    msg += " See `forge models`."
    raise click.ClickException(msg)


def _warn_about_other_sessions(repo_name: str) -> None:
    """Point out overlapping sessions on this repo and leftovers worth cleaning."""
    try:
        running = [c for c in list_forge_containers()
                   if c["repo"] == repo_name and not c["orphaned"]]
        stale = stale_containers()
    except Exception:  # advisory only; never block a session on it
        return
    if running:
        names = ", ".join(c["name"] for c in running)
        click.echo(f"Note: another session is already running on {repo_name} ({names}). "
                   "Have each agent work on its own branch to avoid push conflicts.")
    if stale:
        click.echo(f"Note: {len(stale)} stale forge container(s) found; "
                   "`forge clean` lists them.")


def _safe_record(event: str, session_id: str, **fields: object) -> None:
    """History is a record, not a dependency: a write failure never ends a session."""
    try:
        history.record(event, session_id, **fields)
    except OSError as e:
        click.echo(f"Warning: could not write session history: {e}", err=True)


def _save_transcripts(container_id: str, adapter: AgentAdapter, session_id: str) -> list[str]:
    if not adapter.transcript_paths:
        return []
    try:
        container = _docker_client().containers.get(container_id)
        return history.save_transcripts(
            container, adapter.transcript_paths, history.session_dir(session_id))
    except Exception as e:
        click.echo(f"Warning: could not save the agent transcript: {e}", err=True)
        return []


def _forgejo_activity(config: ForgeConfig, owner: str, repo_name: str,
                      since: str) -> dict:
    """Branches pushed and PRs opened on Forgejo since *since* (ISO 8601, UTC)."""
    from datetime import datetime

    def after(ts: str | None) -> bool:
        try:
            return bool(ts) and datetime.fromisoformat(ts) >= datetime.fromisoformat(since)
        except ValueError:
            return False

    try:
        with ForgejoClient(config) as forgejo:
            branches = [b["name"] for b in forgejo.list_branches(owner, repo_name)
                        if after(b.get("commit", {}).get("timestamp"))]
            prs = [{"number": p["number"], "title": p["title"], "url": p["html_url"]}
                   for p in forgejo.list_pull_requests(owner, repo_name)
                   if after(p.get("created_at"))]
    except Exception:
        return {"branches": None, "prs": None}  # unknown, not "none"
    return {"branches": branches, "prs": prs}


def _summarize(session_id: str, transcripts: list[str], activity: dict) -> None:
    branches, prs = activity.get("branches"), activity.get("prs")
    if branches:
        click.echo(f"Branches pushed: {', '.join(branches)}")
    if prs:
        click.echo("PRs opened: " + ", ".join(f"#{p['number']}" for p in prs))
    if transcripts:
        click.echo(f"Transcript saved: {history.session_dir(session_id)}")
    click.echo(f"Session recorded: forge history {session_id}")


def start_session(
    config: ForgeConfig,
    repo_path: str,
    agent: str,
    adapter: AgentAdapter,
    passthrough: bool = False,
    private: bool = False,
) -> None:
    """Run the full forge session flow.

    *private* creates the Forgejo repo as private -- used by ``forge local``,
    whose whole premise is files that must not be shared.
    """
    path = Path(repo_path).resolve()

    # 1. Validate git repo
    if not is_git_repo(path):
        click.echo(f"Error: {path} is not a git repository.", err=True)
        raise SystemExit(1)

    repo_root = get_repo_root(path)
    repo_name = get_repo_name(repo_root)
    branch = get_current_branch(repo_root)
    click.echo(f"Repository: {repo_name} (branch: {branch})")

    model = "" if passthrough else adapter._model(config)
    if model:
        check_model_available(config, model)

    # 2. Start infrastructure
    click.echo("Ensuring forge infrastructure is running...")
    ensure_infrastructure_running(config)

    # 3. Connect to Forgejo
    with ForgejoClient(config) as forgejo:
        if not forgejo.health_check():
            click.echo("Error: Forgejo is not reachable. Is forge infrastructure running?", err=True)
            raise SystemExit(1)

        owner = forgejo.get_current_user()
        click.echo(f"Forgejo user: {owner}")

        # 4. Ensure repo exists on Forgejo
        if not forgejo.repo_exists(owner, repo_name):
            visibility = "private " if private else ""
            click.echo(f"Creating {visibility}repository {owner}/{repo_name} on Forgejo...")
            forgejo.create_repo(repo_name, private=private)
        elif private and not forgejo.get_repo(owner, repo_name).get("private"):
            # Don't silently change an existing repo's visibility -- but don't
            # push private files into a public one either. Stop and let the
            # operator decide.
            click.echo(
                f"Error: {owner}/{repo_name} already exists on Forgejo and is public.\n"
                "Refusing to push a local-only session into a public repository.\n"
                "Make it private in Forgejo, then re-run.",
                err=True,
            )
            raise SystemExit(1)

        clone_url = forgejo.get_repo_clone_url(owner, repo_name)

        # 5. Add forgejo remote if missing (unauthenticated URL — no token in .git/config)
        if not has_remote(repo_root, "forgejo"):
            add_remote(repo_root, "forgejo", clone_url)
            click.echo("Added 'forgejo' remote.")

        # 6. Push to Forgejo using a temporary authenticated URL
        click.echo(f"Pushing {branch} to Forgejo...")
        original_url = get_remote_url(repo_root, "forgejo")
        if config.forgejo_token:
            auth_url = clone_url.replace("://", f"://{owner}:{config.forgejo_token}@")
            set_remote_url(repo_root, "forgejo", auth_url)
        try:
            push_to_remote(repo_root, "forgejo", branch)
        except Exception as e:
            click.echo(f"Error: push to Forgejo failed: {e}", err=True)
            raise SystemExit(1)
        finally:
            # Best-effort restore so token doesn't persist in .git/config
            if config.forgejo_token:
                try:
                    set_remote_url(repo_root, "forgejo", original_url)
                except GitError:
                    click.echo("Warning: could not restore forgejo remote URL.", err=True)

    _warn_about_other_sessions(repo_name)

    # 7. Launch agent container
    backend = "API pass-through" if passthrough else f"local Ollama, {model}"
    click.echo(f"Starting {agent} agent container ({backend})...")
    session_id = new_container_name(repo_name)
    started_at = history.now_iso()
    _safe_record("start", session_id, repo=repo_name, path=str(repo_root), branch=branch,
                 agent=agent, model=model or "api", passthrough=passthrough, private=private)
    outcome: dict = {"result": "error"}
    container_id = None
    try:
        container_id = run_agent_container(
            config,
            repo_url=clone_url,
            branch=branch,
            repo_name=repo_name,
            agent=agent,
            adapter=adapter,
            passthrough=passthrough,
            model=model,
            name=session_id,
        )
        click.echo(f"Container started. Launching {agent}...")
        click.echo("---")

        # 8. Exec agent interactively and wait
        with _signals_as_exit():
            try:
                code = exec_agent(container_id, adapter, config, passthrough=passthrough)
                outcome = {"result": "ok" if code == 0 else "agent-exit", "exit_code": code}
            except SystemExit as e:
                outcome = {"result": "signal", "exit_code": e.code}
                raise
            except KeyboardInterrupt:
                outcome = {"result": "interrupted"}
                raise
            except Exception as e:
                outcome = {"result": "error", "error": str(e)[:500]}
                raise
            finally:
                transcripts = _save_transcripts(container_id, adapter, session_id)
                adapter.save_state(container_id, config, passthrough)
                click.echo("\n--- Session ended. Cleaning up container...")
                cleanup_container(container_id)
                activity = _forgejo_activity(config, owner, repo_name, started_at)
                _safe_record("end", session_id, transcripts=transcripts, **activity, **outcome)
                _summarize(session_id, transcripts, activity)
    except Exception as e:
        if container_id is None:  # never got as far as a container
            _safe_record("end", session_id, result="error", error=str(e)[:500])
        raise

    click.echo("Done. Review changes in Forgejo at "
               f"{config.forgejo_url}/{owner}/{repo_name}")
