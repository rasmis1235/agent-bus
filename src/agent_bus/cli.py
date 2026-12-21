"""CLI for AgentBus: init, serve (Dashboard + HTTP MCP), mcp (stdio), task/msg/paths, status, and relay."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from agent_bus import __version__
from agent_bus.mcp_app import AgentBusMcpApp, HybridStoreRouter, serve_stdio
from agent_bus.notify import discover_codex_thread, evaluate_hook, find_codex_binary, update_runtime
from agent_bus.server import DEFAULT_PORT_START, create_http_server
from agent_bus.service import (
    install_autostart_service,
    service_status,
    start_detached_daemon,
    stop_daemon,
    uninstall_autostart_service,
)
from agent_bus.setup_wizard import build_universal_connect_info, run_auto_setup, start_daemon_background
from agent_bus.store import AgentBusStore
from agent_bus.utf8 import configure_utf8_stdio, json_dumps_utf8, utf8_subprocess_env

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
    clients_path.write_text(json_dumps_utf8(clients_cfg, indent=2) + "\n", encoding="utf-8")

    print(
        json_dumps_utf8(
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


def _cmd_setup(args: argparse.Namespace) -> int:
    result = run_auto_setup(
        Path(args.repo),
        start_daemon=not args.no_daemon,
        install_service=not args.no_service,
        host=args.host,
        port=args.port,
        auth_token=args.auth_token,
        open_browser=args.open,
    )
    print(json_dumps_utf8(result, indent=2))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    if args.detach:
        info = start_daemon_background(
            repo_dir,
            host=args.host,
            port=args.port,
            auth_token=args.auth_token,
        )
        url = f"http://{info['host']}:{info['port']}"
        if args.open:
            webbrowser.open(f"{url}/")
        print(
            json_dumps_utf8(
                {
                    "ok": True,
                    "detached": True,
                    "pid": info.get("pid"),
                    "dashboardUrl": f"{url}/",
                    "mcpHttpUrl": f"{url}/mcp",
                    "token": info.get("token"),
                    "alreadyRunning": info.get("alreadyRunning", False),
                },
                indent=2,
            )
        )
        return 0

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
        print(json_dumps_utf8(briefing, indent=2))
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
        print(json_dumps_utf8(res, indent=2))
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
        print(json_dumps_utf8(res, indent=2))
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
        print(json_dumps_utf8(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _split_cmd(raw: str) -> list[str]:
    tokens = shlex.split(raw, posix=(sys.platform != "win32"))
    return [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
        for tok in tokens
    ]


def _run_cli_subprocess(cmd_str: str, repo_dir: Path, prompt_text: str) -> subprocess.CompletedProcess[str]:
    full_cmd = _split_cmd(cmd_str)
    env = utf8_subprocess_env()
    if "{prompt}" in full_cmd:
        cmd_exec = [prompt_text if tok == "{prompt}" else tok for tok in full_cmd]
        return subprocess.run(
            cmd_exec, cwd=repo_dir, text=True, encoding="utf-8", errors="replace", env=env, capture_output=True
        )
    return subprocess.run(
        full_cmd, cwd=repo_dir, input=prompt_text, text=True, encoding="utf-8", errors="replace", env=env, capture_output=True
    )


def _cmd_checkpoint(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        res = router.dispatch(
            "task_checkpoint",
            {
                "taskId": args.task_id,
                "agentId": args.agent,
                "progressPct": args.progress,
                "completedSteps": args.completed or [],
                "remainingSteps": args.remaining or [],
                "currentFile": args.current_file or "",
                "currentLocation": args.location or "",
                "filesModified": args.files or [],
                "nextAction": args.next_action or "",
                "notes": args.notes or "",
            },
        )
        print(json_dumps_utf8(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        res = router.dispatch(
            "task_handoff_on_limit",
            {
                "taskId": args.task_id,
                "fromAgent": args.agent,
                "toAgent": args.to or "any",
                "limitReason": args.reason,
                "progressPct": args.progress,
                "completedSteps": args.completed or [],
                "remainingSteps": args.remaining or [],
                "currentFile": args.current_file or "",
                "currentLocation": args.location or "",
                "filesModified": args.files or [],
                "nextAction": args.next_action or "",
                "notes": args.notes or "",
            },
        )
        print(json_dumps_utf8(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        res = router.dispatch("task_resume", {"taskId": args.task_id, "agentId": args.agent})
        print(json_dumps_utf8(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_relay(args: argparse.Namespace) -> int:
    """Wrap any local AI CLI command with live AgentBus context injection and optional limit-failover."""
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
            f"{json_dumps_utf8(briefing, indent=2)}\n\n"
            f"[Task Prompt]\n{args.prompt}\n"
        )
        proc = _run_cli_subprocess(args.cmd, repo_dir, context_block)
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)

        combined_out = f"{proc.stdout}\n{proc.stderr}".lower()
        limit_hit = proc.returncode != 0 or any(
            kw in combined_out
            for kw in ("rate limit", "rate_limit", "quota", "429", "usage limit", "limit reached")
        )

        if limit_hit and args.fallback_cmd:
            fallback_agent = args.fallback_agent or f"{agent_id}-fallback"
            task_id = args.task_id
            if not task_id:
                created = router.dispatch(
                    "task_create",
                    {
                        "title": args.task or "Failover relay task",
                        "createdBy": agent_id,
                        "assignedTo": fallback_agent,
                        "description": args.prompt,
                    },
                )
                task_id = created["taskId"]

            router.dispatch(
                "task_handoff_on_limit",
                {
                    "taskId": task_id,
                    "fromAgent": agent_id,
                    "toAgent": fallback_agent,
                    "limitReason": "rate_limit_or_error",
                    "nextAction": args.prompt,
                    "notes": f"Primary command exited {proc.returncode}; auto-shipping to {fallback_agent}.",
                },
            )
            router.dispatch(
                "agent_register",
                {"agentId": fallback_agent, "client": "cli-fallback", "status": "working"},
            )
            resume_pkg = router.dispatch("task_resume", {"taskId": task_id, "agentId": fallback_agent})
            fb_prompt = f"{resume_pkg['resumePrompt']}\n\n[Original Task Prompt]\n{args.prompt}\n"
            fb_proc = _run_cli_subprocess(args.fallback_cmd, repo_dir, fb_prompt)
            if fb_proc.stdout:
                sys.stdout.write(fb_proc.stdout)
            if fb_proc.stderr:
                sys.stderr.write(fb_proc.stderr)
            router.dispatch(
                "changelog_append",
                {
                    "agentId": fallback_agent,
                    "action": "relay.failover_complete" if fb_proc.returncode == 0 else "relay.failover_failed",
                    "summary": f"Failover relay '{args.fallback_cmd}' exited {fb_proc.returncode}",
                    "taskId": task_id,
                },
            )
            router.dispatch("agent_heartbeat", {"agentId": fallback_agent, "status": "online", "workingOn": ""})
            return fb_proc.returncode

        router.dispatch(
            "changelog_append",
            {
                "agentId": agent_id,
                "action": "relay.complete" if proc.returncode == 0 else "relay.failed",
                "summary": f"CLI relay '{args.cmd}' exited with code {proc.returncode}",
                "taskId": args.task_id or "",
            },
        )
        router.dispatch("agent_heartbeat", {"agentId": agent_id, "status": "online", "workingOn": ""})
        return proc.returncode
    finally:
        if router._store is not None:
            router._store.close()


def _cmd_wait(args: argparse.Namespace) -> int:
    """Block cleanly until an inbox message arrives or a watched task hits a target status (reactive agent wakeup)."""
    repo_dir = Path(args.repo).resolve()
    deadline = time.monotonic() + max(0.5, float(args.timeout))
    interval = max(0.1, float(args.interval))
    target_statuses = {s.strip() for s in (args.statuses or ["done", "in_review", "handoff_ready", "blocked", "cancelled"]) if s.strip()}

    while True:
        router = HybridStoreRouter(repo_dir)
        try:
            brief = router.dispatch("repo_briefing", {"agentId": args.agent})
            inbox = brief.get("myUnreadInbox", [])
            if args.task_id:
                matching_msgs = [m for m in inbox if m.get("taskId") == args.task_id]
                all_tasks = router.dispatch("task_list", {"limit": 200}).get("tasks", [])
                watched_task = next((t for t in all_tasks if t.get("taskId") == args.task_id), None)
                if matching_msgs or (watched_task and watched_task.get("status") in target_statuses):
                    print(
                        json_dumps_utf8(
                            {
                                "event": "task_update_or_reply",
                                "task": watched_task,
                                "messages": matching_msgs or inbox,
                            },
                            indent=2,
                        )
                    )
                    return 0
            elif inbox:
                print(json_dumps_utf8({"event": "inbox_message", "messages": inbox}, indent=2))
                return 0
        finally:
            if router._store is not None:
                router._store.close()

        if time.monotonic() >= deadline:
            print(json_dumps_utf8({"event": "timeout", "agentId": args.agent, "taskId": args.task_id or ""}))
            return 124
        time.sleep(interval)


def _cmd_subscribe(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        res = router.dispatch(
            "agent_subscribe",
            {
                "agentId": args.agent,
                "webhookUrl": args.webhook or "",
                "cliCmd": args.cmd or "",
                "events": args.events if args.events else None,
                "enabled": not args.disable,
            },
        )
        print(json_dumps_utf8(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    """Continuously monitor live auto-pings and messages for an agent, printing/triggering on every arrival."""
    repo_dir = Path(args.repo).resolve()
    last_seq = 0
    store_init = AgentBusStore(repo_dir)
    try:
        last_seq = store_init.latest_event_seq()
    finally:
        store_init.close()
    print(f"AgentBus watcher active for '{args.agent}' on {repo_dir} (from seq={last_seq}). Press Ctrl+C to stop.")
    sys.stdout.flush()

    try:
        while True:
            store = AgentBusStore(repo_dir)
            try:
                events = store.get_events_since(since_seq=last_seq, limit=50)
                for ev in events:
                    last_seq = max(last_seq, int(ev["seq"]))
                    to_raw = str(ev.get("toAgent") or "")
                    targets = {t.strip() for t in to_raw.split(",") if t.strip()}
                    if ev.get("fromAgent") != args.agent and (args.all or args.agent in targets or "all" in targets):
                        print(json_dumps_utf8({"autoPing": ev}), flush=True)
                        if args.on_event_cmd:
                            _run_cli_subprocess(args.on_event_cmd, repo_dir, json_dumps_utf8(ev))
            finally:
                store.close()
            time.sleep(max(0.2, float(args.interval)))
    except KeyboardInterrupt:
        return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    """Lifecycle hook adapter for Antigravity, Codex, and Claude Code (always fails open)."""
    repo_dir = Path(args.repo).resolve()
    if not (repo_dir / ".agentbus" / "bus.db").is_file():
        print("{}")
        return 0
    raw_stdin = ""
    try:
        if sys.stdin is not None and not sys.stdin.isatty():
            raw_stdin = sys.stdin.read()
    except OSError:
        raw_stdin = ""
    try:
        out = evaluate_hook(
            repo_dir,
            client=args.client,
            event=args.event,
            raw_stdin=raw_stdin,
            agent_id=args.agent or "",
        )
        print(json_dumps_utf8(out))
    except Exception:  # noqa: BLE001
        print("{}")
    return 0


def _cmd_bind(args: argparse.Namespace) -> int:
    """Bind an active Codex thread, Claude session, or Antigravity wake preference to this repo."""
    repo_dir = Path(args.repo).resolve()
    updates: dict[str, Any] = {}
    if args.client == "codex":
        tid = (args.thread or "").strip() or (discover_codex_thread(repo_dir) or "")
        if tid:
            updates["threadId"] = tid
        bin_path = find_codex_binary()
        if bin_path:
            updates["codexBin"] = bin_path
        if args.auto_wake:
            updates["autoWake"] = True
    elif args.client == "claude":
        if args.session:
            updates["sessionId"] = args.session.strip()
        if args.auto_wake:
            updates["autoWake"] = True
    elif args.client == "antigravity":
        if args.auto_wake:
            updates["autoSpawnConversation"] = True
    if args.strict:
        updates["strictWake"] = True
    data = update_runtime(repo_dir, args.client, updates)
    print(json_dumps_utf8({"ok": True, "client": args.client, "binding": data.get(args.client, {})}, indent=2))
    return 0


def _cmd_deliveries(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    router = HybridStoreRouter(repo_dir)
    try:
        res = router.dispatch(
            "delivery_list",
            {"targetAgent": args.agent or "", "status": args.status or "", "limit": args.limit},
        )
        print(json_dumps_utf8(res, indent=2))
    finally:
        if router._store is not None:
            router._store.close()
    return 0


def _cmd_service(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    act = args.service_action
    if act == "install":
        res = install_autostart_service(repo_dir, host=args.host, port=args.port, start_now=not args.no_start)
    elif act == "uninstall":
        res = uninstall_autostart_service(repo_dir, stop_now=args.stop_daemon)
    elif act == "start":
        res = start_detached_daemon(repo_dir, host=args.host, port=args.port)
    elif act == "stop":
        res = stop_daemon(repo_dir)
    else:
        res = service_status(repo_dir)
    print(json_dumps_utf8(res, indent=2))
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    info = build_universal_connect_info(Path(args.repo), port=args.port)
    fmt = args.format
    if fmt == "prompt":
        print(info["universalPrompt"])
    elif fmt == "mcp":
        print(json_dumps_utf8(info["mcpServersJson"], indent=2))
    elif fmt == "vscode":
        print(json_dumps_utf8(info["vscodeMcpJson"], indent=2))
    elif fmt == "codex":
        print(info["codexToml"])
    elif fmt == "http":
        print(json_dumps_utf8(info["streamableHttp"], indent=2))
    else:
        print(json_dumps_utf8(info, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-bus", description="Live multi-agent mediator for shared tasks, path locks, inbox, memory & changelog.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .agentbus/, AGENTS.md, and client MCP snippets in a repo")
    p_init.add_argument("--repo", default=".", help="Repository path")
    p_init.add_argument("--force", action="store_true", help="Overwrite AGENTS.md if it exists")
    p_init.set_defaults(func=_cmd_init)

    p_setup = sub.add_parser("setup", help="One-command auto-setup: init repo, wire all installed AI clients, start daemon, and report DONE SETUP")
    p_setup.add_argument("--repo", default=".", help="Target repository path")
    p_setup.add_argument("--host", default="127.0.0.1")
    p_setup.add_argument("--port", type=int, default=DEFAULT_PORT_START)
    p_setup.add_argument("--auth-token", default=None)
    p_setup.add_argument("--no-daemon", action="store_true", help="Configure repo and AI clients without starting background daemon")
    p_setup.add_argument("--no-service", action="store_true", help="Do not install OS login autostart service")
    p_setup.add_argument("--open", action="store_true", help="Open Web Dashboard in browser after setup")
    p_setup.set_defaults(func=_cmd_setup)

    p_serve = sub.add_parser("serve", help="Run the live Dashboard UI, REST API, and Streamable HTTP /mcp daemon")
    p_serve.add_argument("--repo", default=".")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT_START)
    p_serve.add_argument("--auth-token", default=None, help="Static Bearer token for HTTP /mcp & API")
    p_serve.add_argument("--no-auth", action="store_true", help="Disable Bearer auth (local testing only)")
    p_serve.add_argument("--detach", action="store_true", help="Start daemon in background and return immediately")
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

    p_cp = sub.add_parser("checkpoint", help="Save an exact mid-work checkpoint for a task")
    p_cp.add_argument("--repo", default=".")
    p_cp.add_argument("--agent", required=True)
    p_cp.add_argument("--task-id", required=True)
    p_cp.add_argument("--progress", type=int, default=0)
    p_cp.add_argument("--completed", nargs="*", default=[])
    p_cp.add_argument("--remaining", nargs="*", default=[])
    p_cp.add_argument("--current-file", default="")
    p_cp.add_argument("--location", default="")
    p_cp.add_argument("--files", nargs="*", default=[])
    p_cp.add_argument("--next-action", default="")
    p_cp.add_argument("--notes", default="")
    p_cp.set_defaults(func=_cmd_checkpoint)

    p_ho = sub.add_parser("handoff", help="Hand off a task with checkpoint & lock transfer when hitting limits")
    p_ho.add_argument("--repo", default=".")
    p_ho.add_argument("--agent", required=True)
    p_ho.add_argument("--task-id", required=True)
    p_ho.add_argument("--to", default="any")
    p_ho.add_argument("--reason", default="rate_limit")
    p_ho.add_argument("--progress", type=int, default=0)
    p_ho.add_argument("--completed", nargs="*", default=[])
    p_ho.add_argument("--remaining", nargs="*", default=[])
    p_ho.add_argument("--current-file", default="")
    p_ho.add_argument("--location", default="")
    p_ho.add_argument("--files", nargs="*", default=[])
    p_ho.add_argument("--next-action", default="")
    p_ho.add_argument("--notes", default="")
    p_ho.set_defaults(func=_cmd_handoff)

    p_res = sub.add_parser("resume", help="Claim and resume a handed-off task from its latest checkpoint")
    p_res.add_argument("--repo", default=".")
    p_res.add_argument("--agent", required=True)
    p_res.add_argument("--task-id", required=True)
    p_res.set_defaults(func=_cmd_resume)

    p_relay = sub.add_parser("relay", help="Run any external CLI agent with live context injection & limit failover")
    p_relay.add_argument("--repo", default=".")
    p_relay.add_argument("--agent", required=True, help="Agent ID e.g. claude-cli-work")
    p_relay.add_argument("--client", default="cli", help="Client label e.g. claude, codex, gemini, agy")
    p_relay.add_argument("--account", default="", help="Optional account label e.g. work, personal")
    p_relay.add_argument("--cmd", required=True, help="Shell command e.g. 'claude -p {prompt}' or 'codex exec {prompt}'")
    p_relay.add_argument("--prompt", required=True, help="Task instructions for the agent")
    p_relay.add_argument("--task", default="")
    p_relay.add_argument("--task-id", default="", help="Existing taskId to associate with this run")
    p_relay.add_argument("--fallback-agent", default="", help="Agent ID to hand off to if primary hits limits")
    p_relay.add_argument("--fallback-cmd", default="", help="Fallback CLI command if primary hits rate limit / exits non-zero")
    p_relay.set_defaults(func=_cmd_relay)

    p_wait = sub.add_parser("wait", help="Wait for an inbox message or task status transition (reactive wakeup for orchestrators)")
    p_wait.add_argument("--repo", default=".")
    p_wait.add_argument("--agent", required=True, help="Watching agentId e.g. antigravity-lead")
    p_wait.add_argument("--task-id", default="", help="Optional taskId to watch")
    p_wait.add_argument("--statuses", nargs="*", default=["done", "in_review", "handoff_ready", "blocked", "cancelled"])
    p_wait.add_argument("--timeout", type=float, default=600.0)
    p_wait.add_argument("--interval", type=float, default=1.0)
    p_wait.set_defaults(func=_cmd_wait)

    p_sub = sub.add_parser("subscribe", help="Register automatic webhook or CLI auto-wake trigger for an agentId")
    p_sub.add_argument("--repo", default=".")
    p_sub.add_argument("--agent", required=True)
    p_sub.add_argument("--webhook", default="")
    p_sub.add_argument("--cmd", default="", help="CLI command auto-run when pinged (supports {prompt})")
    p_sub.add_argument("--events", nargs="*", default=[])
    p_sub.add_argument("--disable", action="store_true")
    p_sub.set_defaults(func=_cmd_subscribe)

    p_watch = sub.add_parser("watch", help="Continuously stream incoming auto-pings and messages for an agent")
    p_watch.add_argument("--repo", default=".")
    p_watch.add_argument("--agent", required=True)
    p_watch.add_argument("--all", action="store_true", help="Print events targeting any agent on this repo")
    p_watch.add_argument("--on-event-cmd", default="", help="Optional shell command invoked on each incoming ping")
    p_watch.add_argument("--interval", type=float, default=0.5)
    p_watch.set_defaults(func=_cmd_watch)

    p_hook = sub.add_parser("hook", help="Execute client lifecycle hook (antigravity/codex/claude) to auto-inject pings")
    p_hook.add_argument("--repo", default=".")
    p_hook.add_argument("--client", required=True, choices=["antigravity", "codex", "claude"])
    p_hook.add_argument("--event", required=True)
    p_hook.add_argument("--agent", default="")
    p_hook.set_defaults(func=_cmd_hook)

    p_bind = sub.add_parser("bind", help="Bind an active Codex thread or Claude/Antigravity wake target for auto-wake")
    p_bind.add_argument("--repo", default=".")
    p_bind.add_argument("--client", required=True, choices=["antigravity", "codex", "claude"])
    p_bind.add_argument("--thread", default="", help="Codex thread UUID or exact session name")
    p_bind.add_argument("--session", default="", help="Claude Code session ID")
    p_bind.add_argument("--auto-wake", action="store_true")
    p_bind.add_argument("--strict", action="store_true", help="Mark delivery failed/retrying if native wake fails")
    p_bind.set_defaults(func=_cmd_bind)

    p_deliv = sub.add_parser("deliveries", help="Inspect message delivery attempts, retries, channels, and ack state")
    p_deliv.add_argument("--repo", default=".")
    p_deliv.add_argument("--agent", default="")
    p_deliv.add_argument("--status", default="")
    p_deliv.add_argument("--limit", type=int, default=50)
    p_deliv.set_defaults(func=_cmd_deliveries)

    p_svc = sub.add_parser("service", help="Manage always-on IDE-independent laptop service & login autostart")
    p_svc.add_argument("service_action", choices=["install", "uninstall", "status", "start", "stop"])
    p_svc.add_argument("--repo", default=".")
    p_svc.add_argument("--host", default="127.0.0.1")
    p_svc.add_argument("--port", type=int, default=DEFAULT_PORT_START)
    p_svc.add_argument("--no-start", action="store_true", help="Install autostart without launching daemon immediately")
    p_svc.add_argument("--stop-daemon", action="store_true", help="Also stop running daemon when uninstalling")
    p_svc.set_defaults(func=_cmd_service)

    p_cfg = sub.add_parser("config", help="Print universal MCP/HTTP/prompt connection snippets for any AI agent")
    p_cfg.add_argument("--repo", default=".")
    p_cfg.add_argument("--port", type=int, default=DEFAULT_PORT_START)
    p_cfg.add_argument("--format", default="all", choices=["all", "mcp", "vscode", "codex", "http", "prompt"])
    p_cfg.set_defaults(func=_cmd_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
