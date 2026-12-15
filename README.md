# AgentBus

[![CI](https://github.com/rasmis1235/agent-bus/actions/workflows/ci.yml/badge.svg)](https://github.com/rasmis1235/agent-bus/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/rasmis1235/agent-bus)](https://github.com/rasmis1235/agent-bus/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Live multi-agent mediator for Antigravity, Claude, ChatGPT, Cursor, Codex, and CLI/API agents working together on one repository — with one-command auto-setup and exact mid-work handoff when an agent hits limits.**

---

## One-Prompt AI Self-Setup

Hand **any** AI coding agent this repository and paste:

> Install and configure AgentBus (`https://github.com/rasmis1235/agent-bus`) on this project using `pip install agent-bus` (or `pip install -e .` from source) and `agent-bus setup --repo . --open`, then reply with `DONE SETUP`, the Live Web Dashboard URL, and which local AI clients were connected.

Running `agent-bus setup --repo . --open` automatically:
1. Creates `.agentbus/` (SQLite WAL store + markdown mirrors), `AGENTS.md`, `CLAUDE.md`, `.cursor/rules/agent-bus.mdc`, and `.mcp.json`.
2. Detects and wires **`agent-bus`** into installed local AI tools (with `.bak` backups):
   - **Antigravity** (`~/.gemini/config/mcp_config.json`)
   - **Claude Code CLI** (`~/.claude.json`) & **Claude Desktop**
   - **OpenAI Codex CLI/App** (`~/.codex/config.toml`)
   - **Cursor** (`~/.cursor/mcp.json`)
3. Launches the background **Live Web Dashboard + Streamable HTTP `/mcp` daemon** and prints **`"status": "DONE SETUP"`**.

---

## Key Features

- **Chat With One Lead Agent — Or Let Every Peer Divide Tasks**:
  - Talk to one agent (`task_create`, `task_delegate`) to split a feature into parallel tasks across Claude, ChatGPT, Antigravity, and Codex — or use the **Live Web Dashboard** as the human coordinator to assign tasks and message any agent directly.
- **Exact Mid-Work Checkpoint & Rate-Limit Handoff**:
  - Agents save live execution checkpoints (`task_checkpoint`: `progressPct`, `completedSteps`, `remainingSteps`, `currentFile`, `currentLocation`, `filesModified`, `nextAction`, `verificationState`).
  - If an agent hits a usage/rate/context limit mid-task, `task_handoff_on_limit` atomically checkpoints progress, transfers or frees file locks, marks the task `handoff_ready`, and sends an urgent handoff envelope.
  - The next agent or account calls `task_resume(taskId, agentId)` and immediately continues from the exact step and file line without redoing finished work.
- **Automatic CLI Failover (`agent-bus relay --fallback-cmd`)**:
  - Wrap external CLIs (`claude`, `codex`, `gemini`, `agy`) with `--fallback-agent` and `--fallback-cmd`; if the primary CLI hits rate/quota limits or exits non-zero, `agent-bus` automatically ships the checkpoint to the fallback agent and continues execution.
- **22 MCP Tools + REST + Live Web UI (`http://127.0.0.1:47320/`)**:
  - Workspace path locks (`paths_claim`/`paths_check`/`paths_release`), cross-agent inbox (`message_send`/`message_inbox`/`message_ack`), shared memory (`memory_set`/`memory_search`), changelog (`changelog_append`/`changelog_recent`), and 1-call `repo_briefing`.
- **Automatic Task-Finish Ping & Live Event Monitoring (`v0.3.0`)**:
  - **Zero-effort auto-ping:** Finishing, reviewing, blocking, or handing off a task (`task_update`) **automatically pings** the task creator (`createdBy`) and all `task_watch` subscribers in their inbox, emits live **SSE (`/api/events`)** toast/sound alerts on the Web Dashboard, and **auto-wakes** registered agent webhooks or CLI commands (`agent_subscribe` / `agent-bus subscribe`).
  - **Active Orchestrator Monitoring:** Assignees & orchestrators can block/wake immediately using `task_await`, `agent-bus wait`, or run a continuous live watcher (`agent-bus watch --repo . --agent antigravity-lead`).

---

## CLI Cheat Sheet

```bash
# 1. One-command full setup (init + detect AI clients + start detached dashboard)
agent-bus setup --repo /path/to/repo --open

# 2. Check live repo status / briefing
agent-bus status --repo /path/to/repo

# 3. Checkpoint, hand off on limit, and resume from CLI
agent-bus checkpoint --repo . --agent claude-work --task-id T-1234 --progress 60 --current-file src/auth/login.py --next-action "Finish refresh endpoint"
agent-bus handoff --repo . --agent claude-work --task-id T-1234 --to codex-backup --reason rate_limit --progress 60 --next-action "Finish refresh endpoint"
agent-bus resume --repo . --agent codex-backup --task-id T-1234

# 4. Run CLI agent with automatic rate-limit failover
agent-bus relay --repo . --agent claude-work --cmd "claude -p {prompt}" --fallback-agent codex-backup --fallback-cmd "codex exec {prompt}" --prompt "Implement auth endpoints"
```
