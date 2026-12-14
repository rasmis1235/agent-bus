"""CLI for AgentBus: init, serve (Dashboard + HTTP MCP), mcp (stdio), task/msg/paths, status, and relay."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

from agent_bus import __version__
from agent_bus.mcp_app import AgentBusMcpApp, HybridStoreRouter, serve_stdio
from agent_bus.server import DEFAULT_PORT_START, create_http_server
from agent_bus.store import AgentBusStore

AGENTS_MD_TEMPLATE = """# Multi-Agent Collaboration Rules (AgentBus)

This repository uses **AgentBus** as a live mediator across AI agents (Antigravity, Claude, ChatGPT, Cursor, CLI runners).

## Required Workflow for Every Agent Session

1. **Register & Read Briefing First**
   - Call `agent_register` with a unique `agentId` (e.g. `claude-backend`, `chatgpt-tests`, `antigravity-ui`, `cursor-docs`) and your `client`/`accountLabel`.
   - Call `repo_briefing(agentId=...)` to see who is active, which files are locked, open tasks, unread inbox messages, shared memory, and recent changelog entries.
2. **Claim or Create Tasks (`task_claim` / `task_create`)**
   - Never start work on a task another agent already claimed (`status = in_progress`).
   - Delegate follow-up work across tools cleanly with `task_delegate`.
3. **Lock Paths Before Editing (`paths_claim`)**
   - Claim the directory/files you are editing (`paths_claim(agentId, paths=["src/auth/**"])`).
   - If `paths_claim` returns conflicts, coordinate via `message_send` instead of overwriting files.
4. **Update Changelog, Memory & Release Locks**
   - Record key decisions with `memory_set`.
   - When done, call `task_update(taskId, agentId, status="done", releaseClaims=true)` and acknowledge handled inbox messages with `message_ack`.
"""


def _ensure_gitignore_entries(repo_dir: Path) -> bool:
    gi = repo_dir / ".gitignore"
    entries = [".agentbus/bus.db*", ".agentbus/daemon.json"]
    existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    lines = set(existing.splitlines())
    missing = [e for e in entries if e not in lines]
    if not missing:
        return False
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    gi.write_text(existing + prefix + "\n".join(missing) + "\n", encoding="utf-8")
    return True


def _cmd_init(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    store = AgentBusStore(repo_dir)
    store.set_memory(
        key="agentbus.initialized",
        value=f"Initialized AgentBus v{__version__} mediator for {repo_dir.name}.",
        category="setup",
        author="human",
        tags=["setup"],
    )
    store.close()

    _ensure_gitignore_entries(repo_dir)

    agents_md = repo_dir / "AGENTS.md"
    if not agents_md.exists() or args.force:
        agents_md.write_text(AGENTS_MD_TEMPLATE, encoding="utf-8")

    # Emit ready-to-use client MCP snippet bundle inside .agentbus/clients.json
    clients_cfg = {
        "claudeDesktopOrCode": {
            "mcpServers": {
                "agent-bus": {
                    "command": "agent-bus",
                    "args": ["mcp", "--repo", str(repo_dir)],
                }
            }
        },
        "cursor": {
            "mcpServers": {
                "agent-bus": {
                    "command": "agent-bus",
                    "args": ["mcp", "--repo", str(repo_dir)],
                }
            }
        },
        "antigravity": {
            "mcpServers": {
                "agent-bus": {
                    "command": "agent-bus",
                    "args": ["mcp", "--repo", str(repo_dir)],
                }
            }
        },
        "chatgptOrHttp": {
            "startDaemon": f'agent-bus serve --repo "{repo_dir}" --port 47320 --auth-token YOUR_SECRET_TOKEN',
            "streamableHttpUrl": "http://127.0.0.1:47320/mcp",
            "header": "Authorization: Bearer YOUR_SECRET_TOKEN",
        },
    }
    clients_path = repo_dir / ".agentbus" / "client-configs.json"
    clients_path.write_text(json.dumps(clients_cfg, indent=2) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "ok": True,
                "repo": str(repo_dir),
                "agentsMd": str(agents_md),
                "clientConfigs": str(clients_path),
                "next": f'agent-bus serve --repo "{repo_dir}"',
            },
            indent=2,
        )
    )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    srv, token, store, manifest_path = create_http_server(
        repo_dir,
        host=args.host,
        port=args.port,
        auth_token=args.auth_token,
        require_auth=not args.no_auth,
    )
    actual_port = srv.server_address[1]
    url = f"http://{args.host}:{actual_port}"
    print(f"AgentBus v{__version__} listening on {url}")
    print(f"  Dashboard : {url}/")
    print(f"  MCP HTTP  : {url}/mcp")
    print(f"  Manifest  : {manifest_path}")
    if token:
        print(f"  Auth Token: {token}")
    sys.stdout.flush()

    if args.open:
        webbrowser.open(f"{url}/")

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
        store.close()
        if manifest_path.exists():
            try:
                manifest_path.unlink()
            except OSError:
                pass
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    app = AgentBusMcpApp(router)
    try:
        return serve_stdio(app)
    finally:
        if router._store is not None:
            router._store.close()


def _cmd_status(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        briefing = router.dispatch("repo_briefing", {"agentId": args.agent or ""})
        print(json.dumps(briefing, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_task(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        if args.task_action == "create":
            res = router.dispatch(
                "task_create",
                {
                    "title": args.title,
                    "createdBy": args.agent,
                    "description": args.description or "",
                    "assignedTo": args.to or "unassigned",
                    "priority": args.priority,
                    "paths": args.paths or [],
                },
            )
        elif args.task_action == "claim":
            res = router.dispatch("task_claim", {"taskId": args.task_id, "agentId": args.agent})
        elif args.task_action == "delegate":
            res = router.dispatch(
                "task_delegate",
                {
                    "taskId": args.task_id,
                    "fromAgent": args.agent,
                    "toAgent": args.to,
                    "handoffNote": args.note or "",
                },
            )
        elif args.task_action == "update":
            res = router.dispatch(
                "task_update",
                {
                    "taskId": args.task_id,
                    "agentId": args.agent,
                    "status": args.status,
                    "summary": args.summary,
                    "filesChanged": args.files or [],
                    "releaseClaims": args.release_claims,
                },
            )
        else:
            res = router.dispatch(
                "task_list",
                {"status": args.status or "", "assignedTo": args.to or ""},
            )
        print(json.dumps(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_msg(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        if args.msg_action == "send":
            res = router.dispatch(
                "message_send",
                {
                    "fromAgent": args.agent,
                    "toAgent": args.to or "all",
                    "subject": args.subject or "",
                    "body": args.body,
                    "taskId": args.task_id or "",
                },
            )
        else:
            res = router.dispatch(
                "message_inbox",
                {"agentId": args.agent, "unreadOnly": not args.all},
            )
        print(json.dumps(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_paths(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        if args.paths_action == "claim":
            res = router.dispatch(
                "paths_claim",
                {
                    "agentId": args.agent,
                    "paths": args.paths,
                    "mode": args.mode,
                    "ttlMinutes": args.ttl,
                    "reason": args.reason or "",
                },
            )
        elif args.paths_action == "release":
            res = router.dispatch("paths_release", {"agentId": args.agent, "paths": args.paths or []})
        else:
            res = router.dispatch("paths_check", {"paths": args.paths, "requester": args.agent or ""})
        print(json.dumps(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_relay(args: argparse.Namespace) -> int:
    """Wrap any local AI CLI command with live AgentBus briefing context + presence & changelog updates."""
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    agent_id = args.agent
    try:
        router.dispatch(
            "agent_register",
            {
                "agentId": agent_id,
                "client": args.client,
                "accountLabel": args.account or "",
                "status": "working",
                "workingOn": args.task or "CLI relay run",
            },
        )
        briefing = router.dispatch("repo_briefing", {"agentId": agent_id})
        context_block = (
            f"[AgentBus Live Context for {agent_id} on {repo_dir.name}]\n"
            f"Active Agents: {len(briefing['agents'])} | Path Claims: {len(briefing['pathClaims'])} | "
            f"Open Tasks: {len(briefing['activeTasks'])} | Unread Inbox: {len(briefing['myUnreadInbox'])}\n"
            f"{json.dumps(briefing, indent=2)}\n\n"
            f"[Task Prompt]\n{args.prompt}\n"
        )
        raw_tokens = shlex.split(args.cmd, posix=(sys.platform != "win32"))
        full_cmd = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
            for tok in raw_tokens
        ]
        if "{prompt}" in full_cmd:
            cmd_exec = [context_block if tok == "{prompt}" else tok for tok in full_cmd]
            proc = subprocess.run(cmd_exec, cwd=repo_dir, text=True)
        else:
            proc = subprocess.run(full_cmd, cwd=repo_dir, input=context_block, text=True)

        router.dispatch(
            "changelog_append",
            {
                "agentId": agent_id,
                "action": "relay.complete" if proc.returncode == 0 else "relay.failed",
                "summary": f"CLI relay '{args.cmd}' exited with code {proc.returncode}",
            },
        )
        router.dispatch("agent_heartbeat", {"agentId": agent_id, "status": "online", "workingOn": ""})
        return proc.returncode
    finally:
        if router._store is not None:
            router._store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-bus", description="Live multi-agent mediator for shared tasks, path locks, inbox, memory & changelog.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .agentbus/, AGENTS.md, and client MCP snippets in a repo")
    p_init.add_argument("--repo", default=".", help="Repository path")
    p_init.add_argument("--force", action="store_true", help="Overwrite AGENTS.md if it exists")
    p_init.set_defaults(func=_cmd_init)

    p_serve = sub.add_parser("serve", help="Run the live Dashboard UI, REST API, and Streamable HTTP /mcp daemon")
    p_serve.add_argument("--repo", default=".")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT_START)
    p_serve.add_argument("--auth-token", default=None, help="Static Bearer token for HTTP /mcp & API")
    p_serve.add_argument("--no-auth", action="store_true", help="Disable Bearer auth (local testing only)")
    p_serve.add_argument("--open", action="store_true", help="Open Dashboard in default browser")
    p_serve.set_defaults(func=_cmd_serve)

    p_mcp = sub.add_parser("mcp", help="Run MCP server on stdio (auto-proxies to live daemon if running)")
    p_mcp.add_argument("--repo", default=".")
    p_mcp.set_defaults(func=_cmd_mcp)

    p_status = sub.add_parser("status", help="Show live repo briefing (agents, path locks, tasks, memory)")
    p_status.add_argument("--repo", default=".")
    p_status.add_argument("--agent", default="")
    p_status.set_defaults(func=_cmd_status)

    p_task = sub.add_parser("task", help="Manage tasks on the shared board")
    task_sub = p_task.add_subparsers(dest="task_action", required=True)

    pt_c = task_sub.add_parser("create")
    pt_c.add_argument("--repo", default=".")
    pt_c.add_argument("--agent", required=True)
    pt_c.add_argument("--title", required=True)
    pt_c.add_argument("--description", default="")
    pt_c.add_argument("--to", default="unassigned")
    pt_c.add_argument("--priority", default="medium")
    pt_c.add_argument("--paths", nargs="*", default=[])

    pt_cl = task_sub.add_parser("claim")
    pt_cl.add_argument("--repo", default=".")
    pt_cl.add_argument("--agent", required=True)
    pt_cl.add_argument("--task-id", required=True)

    pt_del = task_sub.add_parser("delegate")
    pt_del.add_argument("--repo", default=".")
    pt_del.add_argument("--agent", required=True)
    pt_del.add_argument("--task-id", required=True)
    pt_del.add_argument("--to", required=True)
    pt_del.add_argument("--note", default="")

    pt_up = task_sub.add_parser("update")
    pt_up.add_argument("--repo", default=".")
    pt_up.add_argument("--agent", required=True)
    pt_up.add_argument("--task-id", required=True)
    pt_up.add_argument("--status", default=None)
    pt_up.add_argument("--summary", default=None)
    pt_up.add_argument("--files", nargs="*", default=[])
    pt_up.add_argument("--release-claims", action="store_true")

    pt_ls = task_sub.add_parser("list")
    pt_ls.add_argument("--repo", default=".")
    pt_ls.add_argument("--status", default="")
    pt_ls.add_argument("--to", default="")
    p_task.set_defaults(func=_cmd_task)

    p_msg = sub.add_parser("msg", help="Send or read cross-agent inbox messages")
    msg_sub = p_msg.add_subparsers(dest="msg_action", required=True)
    pm_s = msg_sub.add_parser("send")
    pm_s.add_argument("--repo", default=".")
    pm_s.add_argument("--agent", required=True)
    pm_s.add_argument("--to", default="all")
    pm_s.add_argument("--subject", default="")
    pm_s.add_argument("--body", required=True)
    pm_s.add_argument("--task-id", default="")

    pm_i = msg_sub.add_parser("inbox")
    pm_i.add_argument("--repo", default=".")
    pm_i.add_argument("--agent", required=True)
    pm_i.add_argument("--all", action="store_true")
    p_msg.set_defaults(func=_cmd_msg)

    p_paths = sub.add_parser("paths", help="Claim, release, or check workspace file locks")
    paths_sub = p_paths.add_subparsers(dest="paths_action", required=True)
    pp_c = paths_sub.add_parser("claim")
    pp_c.add_argument("--repo", default=".")
    pp_c.add_argument("--agent", required=True)
    pp_c.add_argument("--paths", nargs="+", required=True)
    pp_c.add_argument("--mode", default="exclusive", choices=["exclusive", "shared"])
    pp_c.add_argument("--ttl", type=int, default=30)
    pp_c.add_argument("--reason", default="")

    pp_r = paths_sub.add_parser("release")
    pp_r.add_argument("--repo", default=".")
    pp_r.add_argument("--agent", required=True)
    pp_r.add_argument("--paths", nargs="*", default=[])

    pp_k = paths_sub.add_parser("check")
    pp_k.add_argument("--repo", default=".")
    pp_k.add_argument("--agent", default="")
    pp_k.add_argument("--paths", nargs="+", required=True)
    p_paths.set_defaults(func=_cmd_paths)

    p_relay = sub.add_parser("relay", help="Run any external CLI agent with live AgentBus context injection")
    p_relay.add_argument("--repo", default=".")
    p_relay.add_argument("--agent", required=True, help="Agent ID e.g. claude-cli-work")
    p_relay.add_argument("--client", default="cli", help="Client label e.g. claude, codex, gemini, agy")
    p_relay.add_argument("--account", default="", help="Optional account label e.g. work, personal")
    p_relay.add_argument("--cmd", required=True, help="Shell command e.g. 'claude -p {prompt}' or 'codex exec {prompt}'")
    p_relay.add_argument("--prompt", required=True, help="Task instructions for the agent")
    p_relay.add_argument("--task", default="")
    p_relay.set_defaults(func=_cmd_relay)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
