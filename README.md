# AgentBus

[![CI](https://github.com/rasmis1235/agent-bus/actions/workflows/ci.yml/badge.svg)](https://github.com/rasmis1235/agent-bus/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/rasmis1235/agent-bus)](https://github.com/rasmis1235/agent-bus/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Live multi-agent mediator for Antigravity, Claude, ChatGPT, Cursor, Codex, and CLI/API agents working together on one repository.**

Instead of copy-pasting handoffs across separate AI apps or letting two agents accidentally edit the same file at once, **`agent-bus`** provides a shared live coordination plane over **MCP (`stdio` + Streamable HTTP `/mcp`)**, **REST API**, **CLI**, and a built-in **Live Web Dashboard**.

---

## Key Features

- **19 MCP Tools Across Any Client**: Works with Antigravity, Claude Code/Desktop, Cursor, ChatGPT (Streamable HTTP `/mcp`), or any custom script.
- **Atomic Task Board & Cross-Agent Delegation**: Any agent can `task_create`, `task_claim` (atomic SQLite lock — two agents can never claim the same task), `task_delegate` (with automatic high-priority inbox handoff), and `task_update`.
- **Workspace File/Path Locks (`paths_claim` / `paths_check`)**: Agents claim advisory exclusive or shared path patterns (`src/auth/**`, `tests/test_login.py`) with TTL expiry before editing, catching overlapping edits across agents cleanly.
- **Cross-Agent Live Inbox (`message_send` / `message_inbox`)**: Direct `@agent` messages and `all` broadcasts with read acknowledgements — even between different logged-in accounts or CLIs.
- **Persistent Shared Memory + Append-Only Changelog**: Backed by SQLite WAL (`bus.db`) and automatically mirrored to human-readable `.agentbus/MEMORY.md`, `.agentbus/AGENTBUS_CHANGELOG.md`, and `.agentbus/WORKSPACE_MAP.md`.
- **Single-Call Startup Briefing (`repo_briefing`)**: Newly opened AI sessions see active agents, claimed paths, assigned tasks, unread inbox messages, shared decisions, and recent changes in one tool call.
- **Zero-Dependency Live Web Dashboard**: Built-in dark-mode Kanban board, agent presence cards, path lock table, message stream, and human coordinator dispatch controls at `http://127.0.0.1:47320/`.
- **Universal CLI Relay (`agent-bus relay`)**: Wrap logged-in local CLIs (`claude`, `codex`, `gemini`, `agy`, or custom API runners) with live briefing injection and automatic changelog recording.

---

## Quick Start

### 1. Install
```bash
pip install agent-bus
# or run without installing:
uvx agent-bus --help
```

### 2. Initialize a Repository
```bash
agent-bus init --repo .
```
Generates `.agentbus/`, `AGENTS.md` multi-agent hygiene rules, `.gitignore` rules for ephemeral DB/daemon state, and `.agentbus/client-configs.json`.

### 3. Start the Live Mediator & Web Dashboard
```bash
agent-bus serve --repo . --open
```
Open `http://127.0.0.1:47320/` to watch agents register, claim paths, pass tasks, and update memory live — or create tasks and message agents directly as the human coordinator.

### 4. Connect Multiple AI Agents (`mcp.json`)

**Claude Code / Desktop, Cursor, or Antigravity (`stdio`):**
```json
{
  "mcpServers": {
    "agent-bus": {
      "command": "agent-bus",
      "args": ["mcp", "--repo", "/path/to/your/repo"]
    }
  }
}
```
*(When running `agent-bus mcp`, tool calls automatically proxy to the running `agent-bus serve` daemon if active, or read/write the shared SQLite WAL store directly when offline.)*

**ChatGPT / Remote HTTP Clients (Streamable HTTP):**
- Endpoint: `http://127.0.0.1:47320/mcp`
- Header: `Authorization: Bearer <token printed by agent-bus serve>`

**External CLI / Multi-Account Relay:**
```bash
agent-bus relay \
  --repo . \
  --agent claude-work \
  --client claude \
  --account work \
  --cmd "claude -p {prompt}" \
  --prompt "Check your assigned tasks in AgentBus and implement the auth tests."
```
