"""CLI entry point for CC Forge."""

from __future__ import annotations

import click

from cc_forge import __version__


class _ForgeGroup(click.Group):
    """Turns git failures into clean CLI errors at one seam.

    ``GitError`` can surface from any command -- a missing ``git`` executable
    is a precondition of the whole tool, not an outcome of one call -- so it is
    handled here rather than wrapped at each of the call sites.
    """

    def invoke(self, ctx: click.Context):
        from cc_forge.git import GitError

        try:
            return super().invoke(ctx)
        except GitError as e:
            raise click.ClickException(str(e)) from e


@click.group(cls=_ForgeGroup, invoke_without_command=True)
@click.version_option(__version__, prog_name="forge")
@click.pass_context
def main(ctx: click.Context) -> None:
    """CC Forge — Local-first AI development forge.

    Run `forge` with no arguments to start an interactive agent session
    in the current git repository.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(run)


def _agent_choices() -> list[str]:
    """Return registered agent names."""
    from cc_forge.agents import REGISTRY
    return list(REGISTRY.keys())


def _with_model(cfg, model: str | None):
    """*cfg* with the session's model overridden when --model was given."""
    from dataclasses import replace

    return replace(cfg, agent_model=model) if model else cfg


@main.command()
@click.option("--repo", default=".", help="Path to git repository (default: current directory).")
@click.option("--agent", default="claude",
              type=click.Choice(list(_agent_choices())),
              help="Agent to use inside the container.")
@click.option("--passthrough", is_flag=True,
              help="Use remote API instead of local Ollama.")
@click.option("--claude", "claude_compat", is_flag=True, hidden=True,
              help="Deprecated alias for --passthrough with --agent claude.")
@click.option("--model", default=None,
              help="Ollama model for this session (default: FORGE_AGENT_MODEL). "
                   "See `forge models`.")
def run(repo: str, agent: str, passthrough: bool, claude_compat: bool,
        model: str | None = None) -> None:
    """Start an interactive agent session."""
    from cc_forge.agents import REGISTRY
    from cc_forge.config import load_config
    from cc_forge.session import start_session

    if claude_compat:
        if agent != "claude":
            raise click.UsageError("--claude can only be used with --agent claude")
        passthrough = True

    adapter = REGISTRY[agent]
    if passthrough and not adapter.supports_passthrough:
        raise click.UsageError(f"--passthrough is not supported for agent '{agent}'")

    if model and passthrough:
        raise click.UsageError("--model selects a local Ollama model; it can't be "
                               "combined with --passthrough")
    cfg = _with_model(load_config(), model)
    start_session(cfg, repo_path=repo, agent=agent, adapter=adapter, passthrough=passthrough)


@main.command(name="local")
@click.argument("directory", type=click.Path(exists=True, file_okay=False, resolve_path=True))
@click.option("--agent", default="aider",
              type=click.Choice(list(_agent_choices())),
              help="Agent to use inside the container (default: aider).")
@click.option("--pull", "pull_into", default=None,
              type=click.Path(file_okay=False, resolve_path=True),
              help="Pull this session's results into an empty directory "
                   "instead of starting a session.")
@click.option("--branch", default=None,
              help="Branch to pull (default: the branch forge local pushed).")
@click.option("--model", default=None,
              help="Ollama model for this session (default: FORGE_AGENT_MODEL). "
                   "See `forge models`.")
def local(directory: str, agent: str, pull_into: str | None, branch: str | None,
          model: str | None = None) -> None:
    """Start a local-only session on a directory of loose files.

    Copies files into a managed git repo, pushes to local Forgejo, and
    launches an agent session backed by local Ollama only.  Cloud
    credentials are never injected.

    Hidden entries (dotfiles and dot-directories) and symlinks are not copied;
    anything skipped is reported.  This mode is for directories of loose files,
    not for git repos or system directories.

    With --pull, no session starts: the results of a previous session on
    DIRECTORY are written into the given empty directory, leaving your
    originals untouched so the merge stays your decision.
    """
    from pathlib import Path

    from cc_forge.agents import REGISTRY
    from cc_forge.config import load_config
    from cc_forge.session import (
        prepare_local_directory,
        pull_local_directory,
        start_session,
    )

    if pull_into:
        if model:
            raise click.UsageError("--model doesn't apply with --pull")
        pull_local_directory(Path(directory), Path(pull_into), branch)
        return

    if branch:
        raise click.UsageError("--branch only applies with --pull")

    adapter = REGISTRY[agent]
    cfg = _with_model(load_config(), model).without_cloud_credentials()
    repo_path = prepare_local_directory(Path(directory))
    start_session(
        cfg,
        repo_path=str(repo_path),
        agent=agent,
        adapter=adapter,
        passthrough=False,
        private=True,
    )


def _walk(cfg, repo: str, remote: str, kinds: tuple[str, ...]) -> None:
    from cc_forge.promote import walk_promotable

    walk_promotable(cfg, repo, remote, kinds, confirm=click.confirm, echo=click.echo)


@main.command()
@click.argument("number", type=int, required=False)
@click.option("--repo", default=".", help="Path to git repository (default: current directory).")
@click.option("--remote", default="origin",
              help="Git remote pointing at the GitHub destination (default: origin).")
def promote(number: int | None, repo: str, remote: str) -> None:
    """Promote a Forgejo PR or issue to GitHub.

    With NUMBER, promote that PR or issue directly (a number resolves to whichever
    it is). With no NUMBER, walk every promotable (open) issue and PR, confirming
    each.
    """
    from cc_forge.config import load_config
    from cc_forge.promote import promote_by_number

    cfg = load_config()
    if number is None:
        _walk(cfg, repo, remote, ("issue", "pr"))
    else:
        click.echo(promote_by_number(cfg, number, repo_path=repo, remote=remote))


@main.command(name="promote-pr")
@click.argument("pr", type=int, required=False)
@click.option("--repo", default=".", help="Path to git repository (default: current directory).")
@click.option("--remote", default="origin",
              help="Git remote pointing at the GitHub destination (default: origin).")
def promote_pr(pr: int | None, repo: str, remote: str) -> None:
    """Promote a Forgejo PR to GitHub. With no PR, walk promotable PRs."""
    from cc_forge.config import load_config
    from cc_forge.promote import promote_pull_request

    cfg = load_config()
    if pr is None:
        _walk(cfg, repo, remote, ("pr",))
    else:
        click.echo(promote_pull_request(cfg, pr, repo_path=repo, remote=remote))


@main.command(name="promote-issue")
@click.argument("issue", type=int, required=False)
@click.option("--repo", default=".", help="Path to git repository (default: current directory).")
def promote_issue(issue: int | None, repo: str) -> None:
    """Promote a Forgejo issue to GitHub. With no ISSUE, walk promotable issues."""
    from cc_forge.config import load_config
    from cc_forge.promote import promote_issue as do_promote_issue

    cfg = load_config()
    if issue is None:
        _walk(cfg, repo, "origin", ("issue",))
    else:
        click.echo(do_promote_issue(cfg, issue, repo_path=repo))


@main.command()
@click.option("--repo", default=".", help="Path to git repository (default: current directory).")
@click.option("--remote", default="origin",
              help="Git remote pointing at the GitHub destination (default: origin).")
@click.option("--base", default="main", help="Branch to sync (default: main).")
@click.option("--dry-run", is_flag=True, help="Show what the sync PR would contain; push nothing.")
def sync(repo: str, remote: str, base: str, dry_run: bool) -> None:
    """Open one GitHub PR bringing GitHub's main up to Forgejo's main.

    For repos where Forgejo is home: the PR is a single commit whose tree matches
    Forgejo, so squash-merging it lands one dated commit on GitHub instead of
    replaying every Forgejo commit.
    """
    from cc_forge.config import load_config
    from cc_forge.promote import sync_to_github

    url = sync_to_github(load_config(), repo_path=repo, remote=remote, base=base,
                         dry_run=dry_run)
    if url:
        click.echo(url)


@main.command(name="pr-show")
@click.argument("pr", type=int)
@click.option("--forgejo-repo", "repo_name", default=None,
              help="Forgejo repo name (default: derive from --repo's origin).")
@click.option("--repo", default=".", help="Path to git repository (used to derive --forgejo-repo).")
def pr_show(pr: int, repo_name: str | None, repo: str) -> None:
    """Print a Forgejo PR's metadata as JSON (head, base, title, body)."""
    import json

    from cc_forge.config import load_config
    from cc_forge.git import get_repo_name, get_repo_root, is_git_repo
    from cc_forge.promote import pr_metadata

    if not repo_name:
        if not is_git_repo(repo):
            raise click.ClickException("Run inside a git repo or pass --forgejo-repo.")
        repo_name = get_repo_name(get_repo_root(repo))

    cfg = load_config()
    click.echo(json.dumps(pr_metadata(cfg, pr, repo_name)))


@main.command()
@click.option("--forgejo-repo", "repo_name", default=None,
              help="Forgejo repo name (default: derive from --repo's origin).")
@click.option("--repo", default=".", help="Path to git repository (used to derive --forgejo-repo).")
@click.option("--days", default=7, show_default=True, type=click.IntRange(min=0),
              help="Keep branches with a commit newer than this many days.")
@click.option("--apply", is_flag=True,
              help="Actually delete stale branches (default: dry run).")
def prune(repo_name: str | None, repo: str, days: int, apply: bool) -> None:
    """Prune stale Forgejo branches (no open PR, not recently active)."""
    from cc_forge.config import load_config
    from cc_forge.git import get_repo_name, get_repo_root, is_git_repo
    from cc_forge.prune import prune_branches, render_summary

    if not repo_name:
        if not is_git_repo(repo):
            raise click.ClickException("Run inside a git repo or pass --forgejo-repo.")
        repo_name = get_repo_name(get_repo_root(repo))

    cfg = load_config()
    result = prune_branches(cfg, repo_name, days=days, apply=apply)
    click.echo(render_summary(result))


def _age(created: str) -> str:
    """Docker's RFC 3339 'Created' timestamp as a compact age (e.g. '3h', '2d')."""
    from datetime import datetime, timezone

    try:
        then = datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return "?"
    secs = int((datetime.now(timezone.utc) - then).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit}"
    return f"{max(secs, 0)}s"


def _render_containers(containers: list[dict]) -> str:
    rows = [("NAME", "STATUS", "AGE", "AGENT", "MODEL", "BRANCH")]
    for c in containers:
        state = "orphaned" if c["orphaned"] else c["status"]
        rows.append((c["name"], state, _age(c["created"]), c["agent"] or "-",
                     c["model"] or "-", c["branch"] or "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  " + "  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip()
                     for r in rows)


@main.command()
@click.option("--all", "show_all", is_flag=True, help="Include stopped containers.")
def status(show_all: bool) -> None:
    """Show forge sessions (running, or all with --all).

    A session is 'orphaned' when its container is still running but the forge
    process that started it is gone; `forge clean` removes those.
    """
    from cc_forge.docker import list_forge_containers

    containers = list_forge_containers(include_stopped=show_all)
    if not containers:
        click.echo("No forge sessions." if show_all else "No running forge sessions.")
        return
    click.echo(_render_containers(containers))


@main.command()
@click.option("--apply", is_flag=True, help="Actually remove them (default: dry run).")
def clean(apply: bool) -> None:
    """Remove stale forge containers and dangling agent images.

    Stale means stopped, dead, or orphaned (running with no forge process
    behind it). Dangling agent images are untagged leftovers of earlier
    agent-image builds; other images on the host are never touched.
    """
    from cc_forge.docker import (
        dangling_agent_images,
        remove_container,
        remove_image,
        stale_containers,
    )

    containers = stale_containers()
    images = dangling_agent_images()
    if not containers and not images:
        click.echo("Nothing to clean.")
        return
    if containers:
        click.echo(f"Stale containers ({len(containers)}):")
        click.echo(_render_containers(containers))
    if images:
        total = sum(i["size"] for i in images) / 1e9
        click.echo(f"Dangling agent images: {len(images)} ({total:.1f} GB)")
    if not apply:
        click.echo("\nDry run — re-run with --apply to remove.")
        return
    for c in containers:
        remove_container(c["id"])
    for i in images:
        remove_image(i["id"])
    click.echo(f"Removed {len(containers)} container(s) and {len(images)} image(s).")


def _duration(start: str | None, end: str | None) -> str:
    from datetime import datetime

    try:
        secs = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return "-"
    return f"{secs // 3600}h{secs % 3600 // 60:02d}m" if secs >= 3600 else f"{secs // 60}m{secs % 60:02d}s"


def _result(s: dict) -> str:
    if s["ended_at"] is None:
        return "no end recorded"
    return s.get("result", "?")


@main.command(name="history")
@click.argument("session_id", required=False)
@click.option("-n", "limit", default=20, show_default=True, help="How many sessions to list.")
@click.option("--repo", "repo_filter", default=None, help="Only sessions for this repo name.")
def history_cmd(session_id: str | None, limit: int, repo_filter: str | None) -> None:
    """List recent forge sessions, or show one in detail.

    SESSION_ID may be any unambiguous prefix of a session id. A session with
    no end recorded was killed outright, or is still running.
    """
    from cc_forge import history

    if session_id:
        s = history.find_session(session_id)
        if s is None:
            raise click.ClickException(f"No single session matches '{session_id}'.")
        _show_session(s, history.session_dir(s["id"]))
        return

    sessions = [s for s in history.load_sessions()
                if not repo_filter or s.get("repo") == repo_filter][:limit]
    if not sessions:
        click.echo("No sessions recorded yet.")
        return
    rows = [("STARTED", "REPO", "AGENT", "MODEL", "DURATION", "RESULT", "PRS", "ID")]
    for s in sessions:
        prs = s.get("prs")
        rows.append(((s["started_at"] or "?")[:16].replace("T", " "), s.get("repo", "?"),
                     s.get("agent", "?"), s.get("model", "?"),
                     _duration(s["started_at"], s["ended_at"]), _result(s),
                     ",".join(f"#{p['number']}" for p in prs) if prs else "-", s["id"]))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        click.echo("  " + "  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())


def _show_session(s: dict, transcript_dir) -> None:
    fields = [
        ("Session", s["id"]),
        ("Repo", f"{s.get('repo', '?')} (branch {s.get('branch', '?')})"),
        ("Path", s.get("path", "?")),
        ("Agent", f"{s.get('agent', '?')} / {s.get('model', '?')}"),
        ("Started", s["started_at"] or "?"),
        ("Ended", s["ended_at"] or "not recorded"),
        ("Duration", _duration(s["started_at"], s["ended_at"])),
        ("Result", _result(s) + (f" (exit {s['exit_code']})" if s.get("exit_code") is not None else "")),
    ]
    if s.get("error"):
        fields.append(("Error", s["error"]))
    branches = s.get("branches")
    if branches is not None:
        fields.append(("Branches", ", ".join(branches) or "none pushed"))
    for label, value in fields:
        click.echo(f"{label + ':':<10} {value}")
    for p in s.get("prs") or []:
        click.echo(f"{'PR:':<10} #{p['number']} {p['title']}  {p['url']}")
    if s.get("transcripts"):
        click.echo(f"{'Transcript:':<10} {transcript_dir}")


_MARKS = {"ok": "✓", "warn": "!", "fail": "✗", "skip": "-"}


@main.command()
@click.option("--quick", is_flag=True,
              help="Skip the connectivity probe from inside forge-network.")
def doctor(quick: bool) -> None:
    """Check configuration and infrastructure; print a fix for each problem."""
    from cc_forge.doctor import run_checks

    checks = run_checks(network=not quick)
    width = max(len(c.name) for c in checks)
    for c in checks:
        click.echo(f"{_MARKS[c.status]} {c.name:<{width}}  {c.detail}")
        if c.hint and c.status in ("warn", "fail"):
            click.echo(f"  {'':<{width}}  → {c.hint}")
    failed = sum(c.status == "fail" for c in checks)
    warned = sum(c.status == "warn" for c in checks)
    click.echo(f"\n{failed} problem(s), {warned} warning(s)." if failed or warned
               else "\nAll good.")
    if failed:
        raise SystemExit(1)


@main.command()
@click.option("--username", default=None,
              help="Forgejo admin to create (fresh install) or to issue the token for.")
@click.option("--email", default=None, help="Email for a newly created admin.")
def setup(username: str | None, email: str | None) -> None:
    """First-time setup: docker gid, stack, Forgejo admin + token, CI runner.

    Safe to re-run: each step is skipped when it's already done, a working
    token is never replaced, and no admin is created when Forgejo has users.
    Finishes with `forge doctor`.
    """
    from cc_forge.bootstrap import run_setup

    run_setup(username=username, email=email)
    click.echo("")
    click.get_current_context().invoke(doctor, quick=False)


@main.command()
def models() -> None:
    """List the models available in Ollama (* marks the configured default)."""
    from cc_forge.agents import bare_model_name
    from cc_forge.config import AGENT_MODEL_DEFAULT, load_config
    from cc_forge.ollama import OllamaError, list_models

    cfg = load_config()
    try:
        available = list_models(cfg.ollama_cpu_url)
    except OllamaError as e:
        raise click.ClickException(str(e))
    current = bare_model_name(cfg.agent_model or AGENT_MODEL_DEFAULT)
    current = current if ":" in current else f"{current}:latest"
    for name in available:
        click.echo(f"{'*' if name == current else ' '} {name}")
    if current not in available:
        click.echo(f"\nConfigured model '{current}' is not available.", err=True)


@main.command()
@click.option("--all", "stop_all", is_flag=True, help="Stop all forge sessions.")
@click.argument("name", required=False)
def stop(name: str | None, stop_all: bool) -> None:
    """Stop forge sessions."""
    from cc_forge.docker import list_forge_containers, stop_container

    containers = list_forge_containers()
    if not containers:
        click.echo("No running forge sessions.")
        return

    if stop_all:
        for c in containers:
            stop_container(c["id"])
            click.echo(f"Stopped {c['name']}")
        return

    if name is None:
        click.echo("Specify a container name or use --all.")
        return

    for c in containers:
        if c["name"] == name or c["id"].startswith(name):
            stop_container(c["id"])
            click.echo(f"Stopped {c['name']}")
            return

    click.echo(f"No forge session matching '{name}'.")
