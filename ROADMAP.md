# CC Forge Roadmap

## Phase 1: Foundation

**Goal**: `forge` CLI works end-to-end for productive interactive sessions.

### Core CLI — Complete
- [x] Python package with `forge` entry point (Click CLI)
- [x] Git module for repo detection and remote management
- [x] Forgejo API client (httpx)
- [x] Docker module for container lifecycle (Docker SDK)
- [x] Docker compose stack: Forgejo + Ollama proxies
- [x] Agent container with Claude Code + Aider
- [x] Entrypoint: clone from Forgejo, start agent
- [x] Session orchestration: `forge` wires it all together
- [x] Unit tests for git and Forgejo modules

### Agent Session Quality — Complete
- [x] Claude Code pass-through mode (`--passthrough`, formerly `--claude`) for using a Max/API account from containers (#34)
- [x] Container CLAUDE.md so the agent knows its environment (#30)
- [x] `gh` CLI shim for Forgejo API in agent containers (#32)
- [x] ~~GPU Ollama proxy for faster local model sessions (#27)~~ — obsolete: a single Ollama now schedules GPU + CPU spillover itself (see 2026-07-14 decision)
- [x] Context window optimization for local models (#28) — measured Claude Code's ~17k-token per-request floor, switched default to `qwen3-coder-64k`, added OpenCode (~2.35x smaller footprint); see `docs/CLAUDE-CODE-LOCAL-MODELS.md`

### CI & Testing
- [x] GitHub Actions CI: pytest on push/PR (#35)
- [x] End-to-end testing on real repos (eval matrices, promote smoke runs, daily use)

### Remaining
- [x] First-time Forgejo setup documentation (README Quick Start + `docker/README.md` runner registration; automation is Phase 2 `forge setup`, #98)
- [x] Model config naming cleanup (`FORGE_CLAUDE_MODEL` → `FORGE_AGENT_MODEL`)

### Shipped since 2026-02-20 (not originally itemized)
- [x] `forge promote` — carry a reviewed Forgejo PR to GitHub (monolith + workstation/server split, #48/#60)
- [x] Agent workframe: harness-agnostic `docker/AGENTS.md` + `/self-review` and `/complexity-audit` commands, injected for every agent (#55)
- [x] Container hardening: per-container memory/PID limits + GitHub token isolation (#47)
- [x] Eval task suite (`scripts/eval/tasks/01–07`) + local-model screening matrices

### Shipped since 2026-06-18
- [x] Forgejo Actions CI + self-hosted runner in the compose stack
- [x] `AgentAdapter` interface and registry; OpenCode as a third harness
- [x] `gh` shim expanded to 9 commands with unified offset routing
- [x] `forge local` — sessions on loose files, with `--pull` to extract results
- [x] Default model switched to `qwen3-coder-64k` on context-budget grounds

## Phase 2: Polish & Robustness

**Goal**: Reliable for daily use.

- [x] `forge setup` — automated first-time config: docker gid, stack, admin + token, runner (#98)
- [x] Error handling and recovery (SIGHUP/SIGTERM still clean up; orphans detected and cleaned)
- [x] Session persistence and history (`forge history`: outcome, Forgejo branches/PRs, agent transcripts)
- [x] Multiple concurrent sessions (collision-proof names; overlap warning)
- [x] `forge status` / `forge stop` — full implementation (`--all`, agent/model/branch/age, orphaned state)
- [x] Container cleanup (`forge clean`: stale containers, dangling agent images)
- [x] Integration tests (`tests/integration`: forge-network reachability incl. socat proxy, #33; skip without the stack)
- [x] Configuration validation and helpful error messages (`forge doctor`)
- [x] Flexible model selection (`--model`, `forge models`, one spelling across harnesses, pre-flight check)

## Phase 3: Remote Access (current)

**Goal**: Use forge from any device on your network.

- [x] Server install script (`scripts/remote-forge/install`)
- [x] Client install for laptops (workstation wrapper; see `docs/WORKSTATION-SETUP.md`)
- [ ] Tailscale-based secure access
- [ ] `forge` works the same from laptop using server resources (partial: promote is local, other subcommands run server-side)

## Phase 4: Autonomous Mode

**Goal**: Agents work unattended on issues.

- [ ] `forge auto <issue>` — agent works on a Forgejo issue, creates PR when done
- [x] Forgejo Actions (CI/CD in forge)
- [ ] Background job management
- [ ] Notification on completion

## Phase 5+: Multi-Agent Teams

**Goal**: Specialized agent teams with adversarial quality checks.

- [ ] Dev Team: takes issues, creates PRs
- [ ] Test Team: generates and runs tests
- [ ] Red Team: adversarial review of PRs
- [ ] Blue Team: mutation testing, test quality validation
- [ ] Inter-agent coordination via Forgejo issues and PRs

---

## Decision Log

| Date | Decision | Rationale |
|------|----------|-----------|
| 2025-01-02 | Local-first architecture | Privacy, cost, learning opportunity |
| 2026-01-29 | Aider over Goose for local models | Goose tool-calling fails with local models |
| 2026-02-02 | Claude Code + Ollama works with shim | Ollama Anthropic API + shim for GPU |
| 2026-02-02 | Dual-service Ollama architecture | CPU (11434) + Vulkan GPU (11435) |
| 2026-02-10 | Forge CLI with Forgejo review gate | Safety boundary: no host mount, all work via Forgejo |
| 2026-02-10 | Click + httpx + Docker SDK | Lightweight, modern, reliable |
| 2026-02-20 | Claude Code pass-through option | Local models too slow for testing; Max account keeps isolation benefits |
| 2026-02-20 | CI as high priority | 22 merged PRs with zero CI; need regression protection |
| 2026-02-20 | Session history tracking | No record of what agents did; need observability |
| 2026-07-14 | Single Ollama for GPU+CPU (retire dual-service) | Modern Ollama auto-schedules GPU + CPU spillover on one endpoint; the second proxy became dead weight. Supersedes 2026-02-02. |
| 2026-09-16 | Default to `qwen3-coder-64k` | Claude Code's tool schemas + system prompt consume ~53% of a 32k window before any work; 64k roughly triples usable context at ~45% speed cost |
| 2026-11-11 | Phase 1 declared complete | #27 obsoleted by single-Ollama decision; #28 addressed by 64k default + OpenCode; #33 folded into Phase 2 integration tests |
| 2026-11-11 | Phase 2 complete; Tailscale deferred | Lifecycle, history, setup/doctor and integration tests shipped; Tailscale needs hands-on sudo setup, so it waits |

---

*Last updated: 2026-11-11 — Closed out Phase 1; recorded adapter registry, OpenCode, `forge local`, Forgejo CI, and remote-forge progress*
