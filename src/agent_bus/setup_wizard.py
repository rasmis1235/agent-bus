"""Zero-friction one-command setup wizard for AgentBus across all local AI clients."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import webbrowser
from pathlib import Path
from typing import Any

from agent_bus import __version__
from agent_bus.notify import discover_codex_thread, find_codex_binary, update_runtime
from agent_bus.service import (
    check_running_daemon as _check_running_daemon,
    install_autostart_service,
    resolve_agent_bus_cli as resolve_mcp_command,
    start_detached_daemon as start_daemon_background,
)
from agent_bus.store import AgentBusStore
from agent_bus.utf8 import UTF8_ENV_VARS, json_dumps_utf8

AGENTS_RULES = """# Multi-Agent Collaboration Rules (AgentBus)

This repository uses **AgentBus** (`agent-bus`) as an always-on live mediator across Antigravity, Claude, ChatGPT/Codex, Cursor, Windsurf, Gemini CLI, OpenCode, VS Code, and custom CLI/HTTP agents.

## Mandatory Loop for Every AI Agent

1. **Onboard, Register & Read Live Briefing First**
   - Call `agent_onboard(client="<your_client>", workingOn="<summary>")` (or `agent_register` + `repo_briefing`) immediately when starting so you register your identity, learn active locks/tasks, and read incoming unread pings.
   - HTTP/API agents can read `http://127.0.0.1:47320/guide` or `/.well-known/agent-bus.json` for connection instructions.
2. **Claim, Delegate & Monitor Tasks (`task_claim` / `task_create` / `task_delegate` / `task_await`)**
   - Pick up `handoff_ready` work with `task_resume(taskId, agentId)` so you continue from the exact checkpoint and file location.
   - Break large requests into sub-tasks (`task_create`, `task_delegate`) so other connected agents can work in parallel.
   - **Auto-Monitor Delegated Work:** Whenever you assign a task to another agent, call `task_await(agentId=<your_id>, taskId=<task_id>, timeoutSeconds=120)` (or run `agent-bus wait --agent <your_id> --task-id <task_id>` in background, or register `agent_subscribe`) so you automatically wake up when it finishes!
3. **Lock Files Before Editing (`paths_claim`)**
   - Claim paths/globs (`paths_claim(agentId, paths=["src/auth/**"])`) before writing code. Never overwrite paths locked by another active agent.
4. **Checkpoint & Hand Off Cleanly If Hitting Limits (`task_checkpoint` / `task_handoff_on_limit`)**
   - Periodically save progress with `task_checkpoint`.
   - If you hit a usage limit, quota exhaustion, or context limit mid-task, call `task_handoff_on_limit(...)` immediately with `completedSteps`, `remainingSteps`, `currentFile`, `currentLocation`, `filesModified`, `nextAction`, and `limitReason` so another agent or account continues seamlessly without losing work.
5. **Acknowledge Pings & Close Out Done Tasks (Triggers Auto-Ping)**
   - Call `message_ack` / `delivery_ack` after processing incoming messages.
   - Call `memory_set` for key architectural decisions, and `task_update(taskId, agentId, status="done", releaseClaims=true)` — AgentBus **automatically pings** the task creator and all subscribed watchers (`task_watch`), plus pushes live SSE alerts and client wake notifications.
"""

CURSOR_RULE = """---
description: Coordinate with other AI agents on this repo via AgentBus MCP
alwaysApply: true
---
Before editing files or picking work, call `agent_onboard` (or `agent_register` + `repo_briefing`) on the `agent-bus` MCP server. When assigning tasks to another agent, call `task_await` or run `agent-bus wait` to monitor completion automatically. Claim file locks (`paths_claim`), save checkpoints (`task_checkpoint`), call `task_handoff_on_limit` if hitting limits, call `message_ack` on processed pings, and finish with `task_update(status="done")` to auto-ping watchers.
"""


def ensure_gitignore(repo_dir: Path) -> None:
    gi = repo_dir / ".gitignore"
    entries = [
        ".agentbus/bus.db*",
        ".agentbus/daemon.json",
        ".agentbus/runtime.json",
        ".agentbus/hook_seen.json",
    ]
    existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    lines = set(existing.splitlines())
    missing = [e for e in entries if e not in lines]
    if missing:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        gi.write_text(existing + prefix + "\n".join(missing) + "\n", encoding="utf-8")


def _format_hook_cmd(repo_dir: Path, client: str, event: str) -> str:
    cmd, base_args = resolve_mcp_command()
    prefix_parts = [cmd if " " not in cmd else f'"{cmd}"', *base_args]
    exe_str = " ".join(prefix_parts)
    return f'{exe_str} hook --client {client} --event {event} --repo "{repo_dir}"'


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _merge_hook_group_list(groups: Any, command: str, *, matcher: str | None = None) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    if isinstance(groups, list):
        for g in groups:
            if not isinstance(g, dict):
                continue
            hooks = g.get("hooks")
            if isinstance(hooks, list) and any(
                isinstance(h, dict) and "agent-bus" in str(h.get("command") or "") and " hook " in str(h.get("command") or "")
                for h in hooks
            ):
                continue
            kept.append(g)
    entry: dict[str, Any] = {"hooks": [{"type": "command", "command": command, "timeout": 10}]}
    if matcher is not None:
        entry["matcher"] = matcher
    kept.append(entry)
    return kept


def _merge_antigravity_hooks(hooks_path: Path, repo_dir: Path) -> bool:
    if hooks_path.is_file():
        backup = hooks_path.with_suffix(".json.bak")
        if not backup.exists():
            backup.write_text(hooks_path.read_text(encoding="utf-8"), encoding="utf-8")
    data = _read_json_dict(hooks_path)
    data["agent-bus-auto-ping"] = {
        "SessionStart": [{"type": "command", "command": _format_hook_cmd(repo_dir, "antigravity", "SessionStart"), "timeout": 10}],
        "PreInvocation": [{"type": "command", "command": _format_hook_cmd(repo_dir, "antigravity", "PreInvocation"), "timeout": 10}],
        "Stop": [{"type": "command", "command": _format_hook_cmd(repo_dir, "antigravity", "Stop"), "timeout": 10}],
    }
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    hooks_path.write_text(json_dumps_utf8(data, indent=2) + "\n", encoding="utf-8")
    return True


def _merge_codex_or_claude_hooks(
    cfg_path: Path,
    repo_dir: Path,
    *,
    client: str,
    create_parent_backup: bool = True,
) -> bool:
    if cfg_path.is_file():
        if create_parent_backup:
            backup = cfg_path.with_suffix(".json.bak")
            if not backup.exists():
                backup.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
        raw_text = cfg_path.read_text(encoding="utf-8-sig")
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            return False
        if not isinstance(data, dict):
            return False
    else:
        data = {}

    hooks_obj = data.setdefault("hooks", {})
    if not isinstance(hooks_obj, dict):
        return False

    for ev, matcher in (
        ("SessionStart", None),
        ("UserPromptSubmit", None),
        ("PostToolUse", "*"),
        ("Stop", None),
    ):
        hooks_obj[ev] = _merge_hook_group_list(
            hooks_obj.get(ev),
            _format_hook_cmd(repo_dir, client, ev),
            matcher=matcher,
        )

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json_dumps_utf8(data, indent=2) + "\n", encoding="utf-8")
    return True


def configure_client_hooks(repo_dir: Path, *, home_dir: Path | None = None) -> list[str]:
    """Install lifecycle auto-ping hooks for Antigravity, Codex, and Claude Code."""
    home = (home_dir or Path.home()).resolve()
    configured: list[str] = []

    # Project-local hooks inside repo_dir
    if _merge_antigravity_hooks(repo_dir / ".agents" / "hooks.json", repo_dir):
        configured.append(f"antigravity:repo ({repo_dir / '.agents' / 'hooks.json'})")
    if _merge_codex_or_claude_hooks(repo_dir / ".codex" / "hooks.json", repo_dir, client="codex"):
        configured.append(f"codex:repo ({repo_dir / '.codex' / 'hooks.json'})")
    if _merge_codex_or_claude_hooks(repo_dir / ".claude" / "settings.json", repo_dir, client="claude"):
        configured.append(f"claude:repo ({repo_dir / '.claude' / 'settings.json'})")

    # Global client hooks (preserves existing user settings/plugins while forwarding active repo)
    if (home / ".gemini").is_dir():
        agy_global = home / ".gemini" / "config" / "hooks.json"
        if _merge_antigravity_hooks(agy_global, repo_dir):
            configured.append(f"antigravity:global ({agy_global})")
    if (home / ".codex").is_dir():
        codex_global = home / ".codex" / "hooks.json"
        if _merge_codex_or_claude_hooks(codex_global, repo_dir, client="codex"):
            configured.append(f"codex:global ({codex_global})")
    if (home / ".claude").is_dir() or (home / ".claude.json").is_file():
        claude_global = home / ".claude" / "settings.json"
        if _merge_codex_or_claude_hooks(claude_global, repo_dir, client="claude"):
            configured.append(f"claude:global ({claude_global})")

    return configured


def _append_section_if_missing(path: Path, marker: str, content: str) -> None:
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
        if marker in existing:
            return
        sep = "\n\n" if existing.strip() else ""
        path.write_text(existing.rstrip() + sep + content, encoding="utf-8")
    else:
        path.write_text(content, encoding="utf-8")


def _merge_json_mcp(config_path: Path, server_entry: dict[str, Any], *, root_key: str = "mcpServers") -> bool:
    if config_path.is_file():
        backup = config_path.with_suffix(config_path.suffix + ".bak")
        if not backup.exists():
            backup.write_text(config_path.read_text(encoding="utf-8"), encoding="utf-8")
        try:
            data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            return False
        if not isinstance(data, dict):
            return False
    else:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}

    servers = data.setdefault(root_key, {})
    if not isinstance(servers, dict):
        return False
    servers["agent-bus"] = server_entry
    config_path.write_text(json_dumps_utf8(data, indent=2) + "\n", encoding="utf-8")
    return True


def _merge_codex_toml(config_path: Path, command: str, args: list[str]) -> bool:
    if not config_path.is_file():
        return False
    raw = config_path.read_text(encoding="utf-8")
    backup = config_path.with_suffix(".toml.bak")
    if not backup.exists():
        backup.write_text(raw, encoding="utf-8")

    # Strip any prior [mcp_servers.agent-bus] section line-by-line until the next top-level TOML header
    kept_lines: list[str] = []
    skipping = False
    for line in raw.splitlines():
        stripped = line.strip()
        if re.match(r"^\[mcp_servers\.agent-bus(?:\.|\])", stripped):
            skipping = True
            continue
        if skipping and stripped.startswith("[") and not stripped.startswith("[mcp_servers.agent-bus"):
            skipping = False
        if not skipping:
            kept_lines.append(line)

    cleaned = "\n".join(kept_lines).rstrip()
    cmd_escaped = command.replace("'", "''")
    args_json = json_dumps_utf8(args)
    env_lines = "\n".join(f'  {k} = "{v}"' for k, v in UTF8_ENV_VARS.items())
    block = (
        f"\n\n[mcp_servers.agent-bus]\n"
        f"command = '{cmd_escaped}'\n"
        f"args = {args_json}\n\n"
        f"  [mcp_servers.agent-bus.env]\n"
        f"{env_lines}\n"
    )
    config_path.write_text((cleaned + block) if cleaned else block.lstrip(), encoding="utf-8")
    return True


def configure_local_clients(repo_dir: Path, *, home_dir: Path | None = None) -> list[str]:
    """Detect and wire agent-bus MCP entries into installed local AI tools."""
    home = (home_dir or Path.home()).resolve()
    cmd, base_args = resolve_mcp_command()
    mcp_entry: dict[str, Any] = {
        "command": cmd,
        "args": [*base_args, "mcp", "--repo", str(repo_dir)],
        "env": dict(UTF8_ENV_VARS),
    }

    configured: list[str] = []

    # 1. Project-local .mcp.json (Claude Code / universal MCP discovery)
    if _merge_json_mcp(repo_dir / ".mcp.json", mcp_entry):
        configured.append(f"project:.mcp.json ({repo_dir / '.mcp.json'})")

    # 2. Antigravity global config
    if (home / ".gemini").is_dir():
        agy_cfg = home / ".gemini" / "config" / "mcp_config.json"
        if _merge_json_mcp(agy_cfg, mcp_entry):
            configured.append(f"antigravity ({agy_cfg})")

    # 3. Claude Code CLI (~/.claude.json) & fclaude FreeRoute wrapper
    claude_cli_cfg = home / ".claude.json"
    if claude_cli_cfg.is_file() and _merge_json_mcp(claude_cli_cfg, mcp_entry):
        configured.append(f"claude-code ({claude_cli_cfg})")
        if shutil.which("fclaude"):
            configured.append("fclaude (FreeRoute wrapper -> ~/.claude.json)")

    # 4. Claude Desktop
    if os.name == "nt":
        claude_desk_dir = home / "AppData" / "Roaming" / "Claude"
    elif sys.platform == "darwin":
        claude_desk_dir = home / "Library" / "Application Support" / "Claude"
    else:
        claude_desk_dir = home / ".config" / "Claude"
    claude_desk_cfg = claude_desk_dir / "claude_desktop_config.json"
    if claude_desk_dir.is_dir() and _merge_json_mcp(claude_desk_cfg, mcp_entry):
        configured.append(f"claude-desktop ({claude_desk_cfg})")

    # 5. OpenAI Codex (~/.codex/config.toml)
    codex_cfg = home / ".codex" / "config.toml"
    if codex_cfg.is_file() and _merge_codex_toml(codex_cfg, cmd, mcp_entry["args"]):
        configured.append(f"codex ({codex_cfg})")

    # 6. Cursor (~/.cursor/mcp.json)
    if (home / ".cursor").is_dir():
        cursor_cfg = home / ".cursor" / "mcp.json"
        if _merge_json_mcp(cursor_cfg, mcp_entry):
            configured.append(f"cursor ({cursor_cfg})")

    # 7. Gemini CLI (~/.gemini/settings.json)
    gemini_settings = home / ".gemini" / "settings.json"
    if gemini_settings.is_file() and _merge_json_mcp(gemini_settings, mcp_entry):
        configured.append(f"gemini-cli ({gemini_settings})")

    # 8. Windsurf (~/.codeium/windsurf/mcp_config.json)
    windsurf_dir = home / ".codeium" / "windsurf"
    if windsurf_dir.is_dir():
        ws_cfg = windsurf_dir / "mcp_config.json"
        if _merge_json_mcp(ws_cfg, mcp_entry):
            configured.append(f"windsurf ({ws_cfg})")

    # 9. VS Code (.vscode/mcp.json when .vscode exists)
    if (repo_dir / ".vscode").is_dir():
        vscode_cfg = repo_dir / ".vscode" / "mcp.json"
        if _merge_json_mcp(vscode_cfg, {"type": "stdio", **mcp_entry}, root_key="servers"):
            configured.append(f"vscode ({vscode_cfg})")

    # 10. OpenCode (~/.config/opencode/opencode.json)
    opencode_dir = home / ".config" / "opencode"
    if opencode_dir.is_dir():
        oc_cfg = opencode_dir / "opencode.json"
        oc_entry = {"type": "local", "command": [mcp_entry["command"], *mcp_entry["args"]], "enabled": True}
        if _merge_json_mcp(oc_cfg, oc_entry, root_key="mcp"):
            configured.append(f"opencode ({oc_cfg})")

    return configured


def build_universal_connect_info(repo_dir: Path, *, port: int = 47320) -> dict[str, Any]:
    """Generate universal copy-paste configs & prompt so any AI client can connect."""
    resolved = Path(repo_dir).resolve()
    cmd, base_args = resolve_mcp_command()
    args = [*base_args, "mcp", "--repo", str(resolved)]
    http_base = f"http://127.0.0.1:{port}"
    return {
        "repo": str(resolved),
        "stdioMcp": {"command": cmd, "args": args},
        "mcpServersJson": {"mcpServers": {"agent-bus": {"command": cmd, "args": args}}},
        "vscodeMcpJson": {"servers": {"agent-bus": {"type": "stdio", "command": cmd, "args": args}}},
        "codexToml": f"[mcp_servers.agent-bus]\ncommand = '{cmd}'\nargs = {json_dumps_utf8(args)}",
        "streamableHttp": {
            "url": f"{http_base}/mcp",
            "guideUrl": f"{http_base}/guide",
            "wellKnownUrl": f"{http_base}/.well-known/agent-bus.json",
            "tokenFile": str(resolved / ".agentbus" / "daemon.json"),
        },
        "universalPrompt": (
            f'Connect to AgentBus for "{resolved}" via the `agent-bus` MCP server '
            f"(or HTTP {http_base}/guide). Call `agent_onboard(client=\"<your-name>\", workingOn=\"<task>\")` "
            "first to register yourself, read unread pings and active file locks, and follow the returned instructions."
        ),
    }


def run_auto_setup(
    repo_dir: Path,
    *,
    home_dir: Path | None = None,
    start_daemon: bool = True,
    install_service: bool = True,
    host: str = "127.0.0.1",
    port: int = 47320,
    auth_token: str | None = None,
    open_browser: bool = False,
) -> dict[str, Any]:
    """Full zero-friction setup: init DB/docs, wire all local AI clients, install autostart service, and launch daemon."""
    resolved = Path(repo_dir).resolve()
    resolved.mkdir(parents=True, exist_ok=True)

    store = AgentBusStore(resolved)
    store.set_memory(
        key="agentbus.initialized",
        value=f"Initialized AgentBus v{__version__} always-on multi-agent mediator.",
        category="setup",
        author="setup",
        tags=["setup"],
    )
    store.close()

    ensure_gitignore(resolved)

    _append_section_if_missing(resolved / "AGENTS.md", "## Mandatory Loop for Every AI Agent", AGENTS_RULES)
    _append_section_if_missing(resolved / "CLAUDE.md", "## Mandatory Loop for Every AI Agent", AGENTS_RULES)

    cursor_rule_path = resolved / ".cursor" / "rules" / "agent-bus.mdc"
    cursor_rule_path.parent.mkdir(parents=True, exist_ok=True)
    cursor_rule_path.write_text(CURSOR_RULE, encoding="utf-8")

    configured_clients = configure_local_clients(resolved, home_dir=home_dir)
    configured_hooks = configure_client_hooks(resolved, home_dir=home_dir)

    home = (home_dir or Path.home()).resolve()
    codex_tid = discover_codex_thread(resolved, codex_home=home / ".codex")
    if codex_tid:
        update_runtime(
            resolved,
            "codex",
            {"threadId": codex_tid, "codexBin": find_codex_binary() or "", "autoWake": True},
        )

    service_info: dict[str, Any] | None = None
    daemon_info: dict[str, Any] | None = None
    if install_service:
        service_info = install_autostart_service(
            resolved,
            host=host,
            port=port,
            home_dir=home_dir,
            start_now=False,
        )
    if start_daemon:
        daemon_info = start_daemon_background(resolved, host=host, port=port, auth_token=auth_token)
        if open_browser:
            webbrowser.open(f"http://{daemon_info['host']}:{daemon_info['port']}/")

    dashboard_url = (
        f"http://{daemon_info['host']}:{daemon_info['port']}/"
        if daemon_info
        else None
    )
    mcp_http_url = (
        f"http://{daemon_info['host']}:{daemon_info['port']}/mcp"
        if daemon_info
        else None
    )

    return {
        "status": "DONE SETUP",
        "ok": True,
        "version": __version__,
        "repo": str(resolved),
        "dashboardUrl": dashboard_url,
        "mcpHttpUrl": mcp_http_url,
        "authToken": daemon_info.get("token") if daemon_info else None,
        "daemonPid": daemon_info.get("pid") if daemon_info else None,
        "autostartService": service_info,
        "configuredClients": configured_clients,
        "configuredHooks": configured_hooks,
        "codexThreadBound": codex_tid or "",
        "filesCreated": [
            str(resolved / "AGENTS.md"),
            str(resolved / "CLAUDE.md"),
            str(cursor_rule_path),
            str(resolved / ".mcp.json"),
            str(resolved / ".agents" / "hooks.json"),
            str(resolved / ".codex" / "hooks.json"),
            str(resolved / ".claude" / "settings.json"),
        ],
    }
