# Running a Forge Session

This guide walks the Phase-1 loop end to end: hand an agent a task, let it work
in an isolated container, review what it did in Forgejo, and promote the result
to GitHub.

---

## Prerequisites

**On the server (where forge and Docker run):**

- Docker and Docker Compose
- Ollama running locally (see [LOCAL-OLLAMA-SETUP.md](LOCAL-OLLAMA-SETUP.md))
- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- `forge` installed (`uv sync` in the cc_forge checkout)
- A Forgejo admin account and API token (see the README's First-Time Setup)
- `~/.config/forge/config.env` with at least `FORGE_FORGEJO_TOKEN`

**On the workstation (only if you run forge on a separate server):**

- The `forge` wrapper from `scripts/remote-forge/` installed as your `forge`
- SSH access to the server
- The `gh` CLI, authenticated (`gh auth login`)
- A clone of the same repository whose `origin` points at GitHub

If forge and you live on the same machine, ignore the workstation column — the
server prerequisites are all you need.

---

## 1. Start a Session

From any git repository, run:

```bash
forge
```

This launches Claude Code backed by local Ollama models. Behind the scenes forge:

1. Starts the infrastructure (Forgejo + the Ollama proxies) if Forgejo isn't
   already running.
2. Creates the repository on Forgejo if it doesn't exist yet.
3. Pushes your current branch to Forgejo.
4. Launches an agent container that clones from Forgejo — no host mount.
5. Drops you into an interactive Claude Code session inside the container.

### Pick a model

`forge models` lists what Ollama has pulled (`*` marks the configured default), and
`--model` overrides `FORGE_AGENT_MODEL` for one session:

```bash
forge models
forge run --model qwen3-coder-32k
forge run --agent aider --model qwen3-coder-32k    # same spelling for every harness
```

A bare name or `ollama/<name>` both work; each harness gets the form it expects. forge
checks the model exists before starting anything and suggests close matches on a typo.

### Use a remote API instead of local models

```bash
forge run --passthrough
```

Set `FORGE_AGENT_API_KEY` in `config.env` (forge also honors `ANTHROPIC_API_KEY`).
The `--passthrough` flag routes the agent to its remote API instead of the local
Ollama proxy. (`--claude` still works as an alias.)

### Use Aider

```bash
forge run --agent aider
```

Launches Aider against the same Ollama instance instead of Claude Code.

### Use OpenCode

```bash
forge run --agent opencode
```

OpenCode (version 2) reaches Ollama through its OpenAI-compatible endpoint,
configured via an injected `~/.config/opencode/opencode.json` rather than
environment variables. That file also names the session's model, since OpenCode 2's
interactive command takes no `-m` flag.

Worth knowing when choosing: OpenCode's per-request overhead is roughly 7,100
tokens against Claude Code's ~16,800, most of the difference being tool schemas.
On a 64k context that leaves noticeably more room for actual work, and it makes
each turn faster. See
[CLAUDE-CODE-LOCAL-MODELS.md](CLAUDE-CODE-LOCAL-MODELS.md) for the measurements
and the eval results behind that.

### Work on a directory of loose files

```bash
forge local ~/stories
```

For files that aren't a git repo — notes, drafts, documents. Forge copies them
into a managed repo under `~/.config/forge/local-repos/`, pushes it to a
**private** Forgejo repo, and runs a local-only session: cloud credentials are
never injected, so the contents reach nothing but your own machine.

Hidden entries (dotfiles, dot-directories) and symlinks are not copied; anything
skipped is reported. This mode is for loose files, not git repos or system
directories.

### Get the results back

```bash
forge local ~/stories --pull ~/stories-reviewed
```

Writes the session's output into the given directory, which **must be empty or
not exist**. Your originals are never written over — forge won't merge for you,
so you can diff the two and decide what to keep.

If the agent deleted something, that's reported rather than applied: your copy
stays. Add `--branch <name>` if the agent worked on a branch other than the one
`forge local` pushed.

---

## 2. The Agent Workflow

Inside the session the agent has a clone of your repo and can read, edit, commit,
and push. It also has `gh` — a shim that routes pull-request and repo operations
to Forgejo, and issue reads to GitHub. (GitHub reads need `FORGE_GITHUB_TOKEN`
configured; without it, GitHub-bound commands fail.)

A well-behaved session follows this shape:

1. **Understand the task** — read the relevant code until the goal is clear.
2. **Make the change** — the smallest diff that fully solves it.
3. **`/self-review`** — check the diff for correctness, focus, and clarity.
4. **`/complexity-audit`** — check for abstraction or defensive code that isn't
   earning its keep.
5. **Open a PR** — `gh pr create` on Forgejo.

`/self-review` and `/complexity-audit` are Claude Code slash commands injected
into the container. They're the single-agent seed of forge's planned review teams.

---

## 3. Review the Work

When the session ends you're back in your shell; the agent's commits and PR live
in Forgejo. Open the Forgejo web UI (`http://localhost:3000`, or wherever your
instance runs) to read the PR description, the diff, and the commit history.

To iterate, start another session — but note that `forge` pushes your *current
local branch* to Forgejo at startup. If the agent's branch has moved ahead, pull
it into your local checkout first, or that push will be rejected:

```bash
git fetch forgejo
git merge forgejo/<branch-name>
```

That same fetch-and-merge is also how you take the agent's work locally if you
don't intend to open a GitHub PR at all.

---

## 4. Promote to GitHub

`forge promote` copies finished work from Forgejo up to GitHub — a PR's branch
becomes a GitHub PR, an issue becomes a GitHub issue.

```bash
forge promote                   # walk every open (unpromoted) issue and PR, confirm each
forge promote <number>          # promote that PR or issue directly
forge promote-pr [<number>]     # PRs only    (no number → walk promotable PRs)
forge promote-issue [<number>]  # issues only  (no number → walk promotable issues)
```

A bare number resolves to whichever it is — Forgejo shares one number space
between issues and PRs. For a **PR**, promote fetches the agent's branch, pushes
it to your GitHub remote (`origin` by default), and opens a GitHub PR with the
same title and body. For an **issue**, it opens a matching GitHub issue. Either
way the new GitHub item carries a "Promoted from Forgejo …" provenance line.

**Duplicate protection.** Before creating anything on GitHub, promote drops a
marker comment on the Forgejo item (naming the target repo); after the transfer
it adds the resulting URL and closes the item. That marker is a lock — if a run
breaks anywhere, the marker stays and a re-run won't create a second copy; it
tells you the item is already marked and to **delete the marker comment to
re-promote**. So a marked-and-closed item is a confirmed promote (its comments
show the repo and the item URL); a marked-but-open one flags a run that broke
partway. The no-argument walk offers open items.

**Promotion runs where your GitHub credentials are — your machine, never the
container.** The agent container can reach Forgejo but has no GitHub access, so
crossing to GitHub is a deliberate, human-authorized step (in the walk, the
per-item confirm *is* that gate). Setup depends on where you run it:

- **Single host, or a workstation on the same network as Forgejo** —
  `forge promote` reads Forgejo over the network and writes GitHub locally, in
  one process. It needs Forgejo reachable (`FORGE_FORGEJO_URL` +
  `FORGE_FORGEJO_TOKEN` in `config.env`), `gh` authenticated (or
  `FORGE_GITHUB_TOKEN`), and the GitHub target via `FORGE_GITHUB_REPO`
  (`owner/repo`) or `FORGE_GITHUB_OWNER`.

- **Via the SSH wrapper** — the older `scripts/remote-forge/` wrapper still
  handles `promote <pr-number>` by SSHing to the server for metadata then writing
  GitHub locally. Pointing the workstation directly at Forgejo (above) is simpler
  and also covers issues and the walk.

### Options

```bash
forge promote 1 --remote upstream    # push to a remote other than origin
forge promote 1 --repo /path/to/repo
```

### Inspect a PR without promoting

```bash
forge pr-show <pr-number>
```

Prints the head branch, base branch, title, and body as JSON. (It's also the call
the workstation wrapper makes under the hood to fetch metadata from the server.)

### Batch sync: Forgejo as home, GitHub as downstream

For a repo you develop *in* Forgejo (not just agent work), `forge sync` brings GitHub
up to date in one PR instead of promoting each Forgejo PR:

```bash
forge sync --dry-run    # list the Forgejo changes the PR would carry
forge sync              # push forge-sync/<sha> to GitHub and open the PR
```

The PR is a single commit on top of GitHub's `main` whose tree is exactly Forgejo's
`main`; individual Forgejo commits (and their dates) are not replayed. **Squash-merge
it** — the next sync finds its starting point by matching GitHub's tree to a Forgejo
commit. `forge sync` refuses if GitHub has changes that aren't on Forgejo, or if an
earlier sync PR is still open. Without `gh` installed it prints a prefilled
compare link instead of creating the PR.

Suggested local setup for such a repo (all per-clone, nothing committed):

```bash
git config remote.pushDefault forgejo           # bare `git push` goes to Forgejo
git branch --set-upstream-to=forgejo/main main
# optional: a .git/hooks/pre-push that rejects pushes to origin except forge-sync/*
```

---

## 5. Sessions and Cleanup

```bash
forge status            # running sessions: agent, model, branch, age
forge status --all      # include stopped containers
forge stop <name>       # or --all
forge clean             # list stale containers and dangling agent images
forge clean --apply     # remove them
```

Closing the terminal or `kill`ing forge still tears the container down. If forge is
killed outright (SIGKILL, a crash), the container keeps running with no session behind
it; `forge status` shows it as **orphaned** and `forge clean` removes it. Only images
built by forge are cleaned, never other images on the host.

### Session history

Every session is recorded locally — repo, branch, agent, model, start/end, outcome
(`ok`, `agent-exit`, `interrupted`, `signal`, `error`), the Forgejo branches pushed and
PRs opened during it, and the agent's own transcript, copied out before the container
is removed:

```bash
forge history                 # recent sessions (-n N, --repo NAME)
forge history <id-prefix>     # one session in detail, with its transcript location
```

Records live in `~/.local/state/forge/` (`$XDG_STATE_HOME/forge`): an append-only
`sessions.jsonl` plus `sessions/<id>/` for transcripts (Claude Code's
`~/.claude/projects`, aider's chat history, OpenCode's session store; credential files
are never copied). A session showing **no end recorded** was killed outright — or is
still running.

Two sessions on the same repo are fine — forge notes the overlap at start; have each
agent work on its own branch to avoid push conflicts.

## 6. Prune Stale Forgejo Branches

Every session pushes a branch to Forgejo. Once its PR is closed, merged, or
abandoned, the branch lingers and clutters the namespace. Clean them up on
demand:

```bash
forge prune            # dry run — lists what it would delete
forge prune --apply    # actually delete the stale branches
```

A branch is kept when it is the default branch, has an **open** PR, or has a
commit newer than `--days` (default 7). Everything else is pruned. Closed/merged
PR *records* are left intact as history.

```bash
forge prune --days 14              # keep anything touched in the last two weeks
forge prune --forgejo-repo cc_forge   # target a repo without deriving from origin
```

---

## Configuration Reference

`forge doctor` checks everything below plus the running stack — config files and their
permissions, the docker gid, containers, runner registration, the Forgejo token, Ollama
and the default model, and what an agent container can reach from forge-network — and
prints a fix for each problem (`--quick` skips the container probe). `forge setup`
handles first-time configuration; see the README.

Settings are read from `~/.config/forge/config.env`, a `.env` file in the working
directory, or environment variables (which take precedence). The common ones:

| Variable | Default | Purpose |
|----------|---------|---------|
| `FORGE_FORGEJO_TOKEN` | *(required)* | Forgejo API token |
| `FORGE_FORGEJO_URL` | `http://localhost:3000` | Forgejo instance URL |
| `FORGE_AGENT_API_KEY` | *(empty)* | API key for `--passthrough` mode (also honors `ANTHROPIC_API_KEY`) |
| `FORGE_AGENT_MODEL` | `qwen3-coder-64k` | Ollama model for the agent (bare or `ollama/` name; `--model` overrides per session) |
| `FORGE_GITHUB_TOKEN` | *(empty)* | GitHub token — for the agent's GitHub reads, and for promote when `gh` isn't authed |
| `FORGE_GITHUB_REPO` | *(empty)* | GitHub `owner/repo` for single-machine promote (or set `FORGE_GITHUB_OWNER`) |
| `FORGE_GITHUB_OWNER` | *(empty)* | GitHub owner; repo name derived from the local directory |
| `FORGE_AGENT_IMAGE` | `cc-forge-agent:latest` | Docker image for agent containers |
| `FORGE_AGENT_MEM_LIMIT` | `4g` | Memory limit per agent container |

This is the set you'll usually touch, not every knob — see `config.py` for the
full list.
