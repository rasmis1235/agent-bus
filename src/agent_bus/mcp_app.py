"""MCP JSON-RPC 2.0 application (25 tools, MCP instructions, Prompts & Resource Push)."""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from agent_bus import __version__
from agent_bus.store import AgentBusStore
from agent_bus.utf8 import configure_utf8_stdio, json_dumps_utf8, utf8_subprocess_env

SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")

MCP_INSTRUCTIONS = """You are connected to **AgentBus** (`agent-bus`), a universal cross-agent live mediator shared across Antigravity, Codex/ChatGPT, Claude Code, Claude Desktop, Cursor, Windsurf, Gemini CLI, OpenCode, and custom HTTP/CLI agents.

## Mandatory Quickstart & Collaboration Loop
1. **Register & Onboard Immediately:** Call `agent_onboard(client="<your_client>", workingOn="<current task>")` (or `agent_register` + `repo_briefing`). If you omit `agentId`, `agent_onboard` generates a clean ID for you and returns unread inbox pings, open tasks, claimed paths, shared memory, and recent changelog.
2. **Lock Files Before Editing:** Call `paths_claim(agentId=..., paths=["src/..."])` before modifying code so parallel agents never collide.
3. **Claim, Delegate & Auto-Monitor Tasks:** Use `task_claim`, `task_create`, `task_delegate`, `task_watch`, and `task_await` to track sub-tasks assigned to other AIs.
4. **Checkpoint & Hand Off on Limits:** Call `task_checkpoint` periodically. If you hit rate limits or context limits, immediately call `task_handoff_on_limit(...)` so another agent resumes at the exact file/line via `task_resume`.
5. **Acknowledge Pings & Close Out Done Work:** Always call `message_ack` / `delivery_ack` after processing incoming messages, and call `task_update(status="done", releaseClaims=true)` when finished so subscribed agents and webhooks receive automatic pings."""


def _detect_git_branch(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=utf8_subprocess_env(),
            timeout=2,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "agent_onboard",
        "Zero-friction universal onboarding: auto-generates an agentId if omitted, registers this AI on the repository bus, detects git branch, and returns full usage instructions + live repo_briefing + pending deliveries in one call.",
        {
            "agentId": {"type": "string", "description": "Optional preferred agentId (auto-generated from client if omitted)"},
            "client": {"type": "string", "description": "e.g. antigravity, codex, chatgpt, claude, cursor, windsurf, gemini-cli, opencode, custom-agent", "default": "unknown"},
            "accountLabel": {"type": "string"},
            "role": {"type": "string", "description": "Optional specialty/role e.g. architect, reviewer, tester"},
            "branch": {"type": "string"},
            "capabilities": {"type": "array", "items": {"type": "string"}},
            "workingOn": {"type": "string"},
        },
    ),
    _tool(
        "agent_register",
        "Register or update an AI agent identity on the repo bus (declare client type, account label, branch, capabilities, and what it is working on).",
        {
            "agentId": {"type": "string", "description": "Unique agent instance name e.g. claude-main, antigravity-arch, chatgpt-tests"},
            "client": {"type": "string", "description": "antigravity, claude, chatgpt, cursor, codex, gemini, api, human"},
            "accountLabel": {"type": "string", "description": "Optional account/profile tag e.g. work, personal, api-key-1"},
            "branch": {"type": "string", "description": "Current git branch"},
            "capabilities": {"type": "array", "items": {"type": "string"}},
            "status": {"type": "string", "default": "online"},
            "workingOn": {"type": "string"},
            "note": {"type": "string"},
        },
        required=["agentId"],
    ),
    _tool(
        "agent_heartbeat",
        "Update an agent's live presence, current status (online/working/blocked/idle/offline), branch, or active focus.",
        {
            "agentId": {"type": "string"},
            "status": {"type": "string"},
            "workingOn": {"type": "string"},
            "currentTaskId": {"type": "string"},
            "branch": {"type": "string"},
        },
        required=["agentId"],
    ),
    _tool(
        "agent_list",
        "List all registered agents on the repository with live status and last-seen timestamps.",
        {},
    ),
    _tool(
        "repo_briefing",
        "Get a complete startup briefing in one call: active agents, claimed file zones, open tasks, unread inbox messages for agentId, shared memory, and recent changelog.",
        {"agentId": {"type": "string", "description": "Your agentId so unread inbox messages are filtered for you"}},
    ),
    _tool(
        "task_create",
        "Create a task on the shared Kanban board targeted at 'unassigned', 'any', or a specific agentId (automatically notifies assignee's inbox).",
        {
            "title": {"type": "string"},
            "createdBy": {"type": "string"},
            "description": {"type": "string"},
            "assignedTo": {"type": "string", "default": "unassigned"},
            "priority": {"type": "string", "enum": ["low", "medium", "high", "urgent"], "default": "medium"},
            "paths": {"type": "array", "items": {"type": "string"}, "description": "Repo paths or globs associated with this task"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "acceptanceCriteria": {"type": "string"},
        },
        required=["title", "createdBy"],
    ),
    _tool(
        "task_claim",
        "Atomically claim an open/unclaimed task so two agents never work on the same task simultaneously.",
        {"taskId": {"type": "string"}, "agentId": {"type": "string"}},
        required=["taskId", "agentId"],
    ),
    _tool(
        "task_delegate",
        "Hand off a task from one agent to another agent (clears active claim and sends a high-priority handoff message).",
        {
            "taskId": {"type": "string"},
            "fromAgent": {"type": "string"},
            "toAgent": {"type": "string"},
            "handoffNote": {"type": "string"},
        },
        required=["taskId", "fromAgent", "toAgent"],
    ),
    _tool(
        "task_update",
        "Update a task's status (open, in_progress, handoff_ready, in_review, blocked, done, cancelled), summary, changed files, or blocker; optionally release agent path locks.",
        {
            "taskId": {"type": "string"},
            "agentId": {"type": "string"},
            "status": {"type": "string", "enum": ["open", "in_progress", "handoff_ready", "in_review", "blocked", "done", "cancelled"]},
            "summary": {"type": "string"},
            "filesChanged": {"type": "array", "items": {"type": "string"}},
            "blocker": {"type": "string"},
            "releaseClaims": {"type": "boolean", "default": False},
        },
        required=["taskId", "agentId"],
    ),
    _tool(
        "task_checkpoint",
        "Save an exact mid-work execution checkpoint (completed steps, remaining steps, current file/line, modified files, next action) so another agent can continue seamlessly if this session hits limits or stops.",
        {
            "taskId": {"type": "string"},
            "agentId": {"type": "string"},
            "progressPct": {"type": "integer", "default": 0},
            "completedSteps": {"type": "array", "items": {"type": "string"}},
            "remainingSteps": {"type": "array", "items": {"type": "string"}},
            "currentFile": {"type": "string"},
            "currentLocation": {"type": "string"},
            "filesModified": {"type": "array", "items": {"type": "string"}},
            "nextAction": {"type": "string"},
            "verificationState": {"type": "string"},
            "workingBranch": {"type": "string"},
            "notes": {"type": "string"},
        },
        required=["taskId", "agentId"],
    ),
    _tool(
        "task_handoff_on_limit",
        "Call this immediately when hitting a rate limit, quota exhaustion, or context limit mid-task: saves the final checkpoint, transfers or releases file locks, marks the task handoff_ready, and sends an urgent exact-resume message to another agent or pool.",
        {
            "taskId": {"type": "string"},
            "fromAgent": {"type": "string"},
            "toAgent": {"type": "string", "default": "any"},
            "limitReason": {"type": "string", "default": "rate_limit"},
            "progressPct": {"type": "integer", "default": 0},
            "completedSteps": {"type": "array", "items": {"type": "string"}},
            "remainingSteps": {"type": "array", "items": {"type": "string"}},
            "currentFile": {"type": "string"},
            "currentLocation": {"type": "string"},
            "filesModified": {"type": "array", "items": {"type": "string"}},
            "nextAction": {"type": "string"},
            "verificationState": {"type": "string"},
            "workingBranch": {"type": "string"},
            "notes": {"type": "string"},
        },
        required=["taskId", "fromAgent"],
    ),
    _tool(
        "task_resume",
        "Claim a handed-off or open task, acquire its workspace path locks, and get the complete exact-resume prompt, latest checkpoint, shared memory, and recent changelog.",
        {
            "taskId": {"type": "string"},
            "agentId": {"type": "string"},
            "ttlMinutes": {"type": "integer", "default": 30},
        },
        required=["taskId", "agentId"],
    ),
    _tool(
        "task_list",
        "List tasks on the shared board, optionally filtered by status or assigned agent.",
        {
            "status": {"type": "string"},
            "assignedTo": {"type": "string"},
            "limit": {"type": "integer", "default": 100},
        },
    ),
    _tool(
        "paths_claim",
        "Claim exclusive or shared advisory write locks on repo files/folders/globs before editing so other agents see where you are working.",
        {
            "agentId": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"}},
            "mode": {"type": "string", "enum": ["exclusive", "shared"], "default": "exclusive"},
            "ttlMinutes": {"type": "integer", "default": 30},
            "reason": {"type": "string"},
        },
        required=["agentId", "paths"],
    ),
    _tool(
        "paths_release",
        "Release file/folder locks held by an agent (releases all held locks if paths omitted).",
        {
            "agentId": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"}},
        },
        required=["agentId"],
    ),
    _tool(
        "paths_check",
        "Check if any other agent currently holds locks overlapping the given repo paths before editing.",
        {
            "paths": {"type": "array", "items": {"type": "string"}},
            "requester": {"type": "string"},
        },
        required=["paths"],
    ),
    _tool(
        "message_send",
        "Send a cross-agent message directly to a specific agentId or broadcast to 'all'.",
        {
            "fromAgent": {"type": "string"},
            "toAgent": {"type": "string", "default": "all"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "taskId": {"type": "string"},
            "priority": {"type": "string", "default": "normal"},
        },
        required=["fromAgent", "body"],
    ),
    _tool(
        "message_inbox",
        "Read messages sent to your agentId (or broadcast to 'all').",
        {
            "agentId": {"type": "string"},
            "unreadOnly": {"type": "boolean", "default": True},
            "limit": {"type": "integer", "default": 50},
        },
        required=["agentId"],
    ),
    _tool(
        "message_ack",
        "Mark one or more inbox message IDs as read/acknowledged for agentId.",
        {
            "agentId": {"type": "string"},
            "messageIds": {"type": "array", "items": {"type": "string"}},
        },
        required=["agentId", "messageIds"],
    ),
    _tool(
        "memory_set",
        "Write or update a persistent shared memory item (architecture decision, convention, gotcha, build command) visible to all agents.",
        {
            "key": {"type": "string"},
            "value": {"type": "string"},
            "category": {"type": "string", "default": "decision"},
            "author": {"type": "string", "default": "system"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        required=["key", "value"],
    ),
    _tool(
        "memory_search",
        "Search persistent cross-agent shared memory entries by text query or category.",
        {
            "query": {"type": "string", "default": ""},
            "category": {"type": "string", "default": ""},
            "limit": {"type": "integer", "default": 50},
        },
    ),
    _tool(
        "changelog_append",
        "Append a structured entry to the shared repo changelog so other agents know what files changed and why.",
        {
            "agentId": {"type": "string"},
            "action": {"type": "string"},
            "summary": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
            "taskId": {"type": "string"},
        },
        required=["agentId", "action", "summary"],
    ),
    _tool(
        "changelog_recent",
        "Read recent cross-agent changelog activity for the repository.",
        {
            "limit": {"type": "integer", "default": 30},
            "agentId": {"type": "string", "default": ""},
        },
    ),
    _tool(
        "task_watch",
        "Subscribe an agentId to receive automatic completion/status pings whenever a task transitions to done, in_review, blocked, or handoff_ready.",
        {"taskId": {"type": "string"}, "agentId": {"type": "string"}},
        required=["taskId", "agentId"],
    ),
    _tool(
        "agent_subscribe",
        "Register an automatic wake webhook URL or CLI command for agentId so AgentBus pushes events/wakes this agent automatically when watched tasks finish or messages arrive.",
        {
            "agentId": {"type": "string"},
            "webhookUrl": {"type": "string", "description": "Optional HTTP callback receiving POST JSON event"},
            "cliCmd": {"type": "string", "description": "Optional shell command run when pinged (supports {prompt} placeholder)"},
            "events": {"type": "array", "items": {"type": "string"}},
            "enabled": {"type": "boolean", "default": True},
        },
        required=["agentId"],
    ),
    _tool(
        "task_await",
        "Wait cleanly until an auto-ping/inbox message arrives for agentId or a watched taskId finishes/changes status (useful after assigning a task to another agent).",
        {
            "agentId": {"type": "string"},
            "taskId": {"type": "string"},
            "timeoutSeconds": {"type": "number", "default": 30},
            "targetStatuses": {"type": "array", "items": {"type": "string"}},
        },
        required=["agentId"],
    ),
    _tool(
        "delivery_ack",
        "Acknowledge receipt of a pushed message delivery (deliveryId or messageId), stopping retries and marking delivery status as 'acked'.",
        {
            "agentId": {"type": "string"},
            "deliveryId": {"type": "string"},
            "messageId": {"type": "string"},
        },
        required=["agentId"],
    ),
    _tool(
        "delivery_list",
        "List message delivery records, retry attempt counts, channels, and acknowledgment timestamps.",
        {
            "targetAgent": {"type": "string", "default": ""},
            "status": {"type": "string", "default": ""},
            "messageId": {"type": "string", "default": ""},
            "limit": {"type": "integer", "default": 50},
        },
    ),
]

MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "agentbus://inbox/all",
        "name": "AgentBus Live Inbox & Pending Pings",
        "description": "Unacknowledged cross-agent messages and live pings on this repository.",
        "mimeType": "application/json",
    },
    {
        "uri": "agentbus://deliveries",
        "name": "AgentBus Message Deliveries",
        "description": "Delivery attempts, retries, channels, and acknowledgment state.",
        "mimeType": "application/json",
    },
    {
        "uri": "agentbus://briefing",
        "name": "AgentBus Live Repo Briefing",
        "description": "Active agents, claimed path zones, open tasks, memory, and changelog.",
        "mimeType": "application/json",
    },
]


MCP_PROMPTS: list[dict[str, Any]] = [
    {
        "name": "agentbus_quickstart",
        "description": "Get step-by-step instructions to register any AI agent on AgentBus, read live repo state, and collaborate cleanly.",
        "arguments": [
            {"name": "client", "description": "Your AI client name (e.g. cursor, windsurf, gemini, claude, codex)", "required": False},
        ],
    },
    {
        "name": "agentbus_handoff",
        "description": "Get exact checkpoint and rate-limit handoff checklist so another agent can seamlessly continue your task.",
        "arguments": [],
    },
]


class HybridStoreRouter:
    """Executes tool calls against a live AgentBus daemon if reachable, falling back seamlessly to SQLite WAL."""

    def __init__(self, repo_dir: Path, direct_store: AgentBusStore | None = None) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self._store = direct_store
        self.daemon_file = self.repo_dir / ".agentbus" / "daemon.json"

    def _get_direct_store(self) -> AgentBusStore:
        if self._store is None:
            self._store = AgentBusStore(self.repo_dir)
        return self._store

    def _try_daemon_call(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        # When direct_store is passed explicitly (daemon itself or tests), run in-process
        if self._store is not None:
            return None
        if not self.daemon_file.is_file():
            return None
        try:
            manifest = json.loads(self.daemon_file.read_text(encoding="utf-8-sig"))
            host = str(manifest.get("host") or "127.0.0.1")
            if host not in {"127.0.0.1", "localhost", "::1"}:
                return None
            port = int(manifest["port"])
            pid = int(manifest.get("pid") or 0)
            token = str(manifest.get("token") or "")
            # Verify daemon PID matches health endpoint before mutating
            with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=1.5) as hresp:
                health = json.loads(hresp.read().decode("utf-8"))
                if not health.get("ok") or (pid and health.get("pid") and int(health["pid"]) != pid):
                    return None
            req = urllib.request.Request(
                f"http://{host}:{port}/api/tool/{tool_name}",
                data=json_dumps_utf8(args).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    **({"Authorization": f"Bearer {token}"} if token else {}),
                },
            )
            timeout_s = max(10.0, float(args.get("timeoutSeconds") or 10.0) + 5.0) if tool_name == "task_await" else 10.0
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    return data["result"]
                raise ValueError(str(data.get("error") or "Daemon tool call failed"))
        except (OSError, ValueError, KeyError, json.JSONDecodeError, http.client.HTTPException, urllib.error.URLError):
            return None

    def dispatch(self, name: str, args: dict[str, Any]) -> Any:
        proxied = self._try_daemon_call(name, args)
        if proxied is not None:
            return proxied

        s = self._get_direct_store()
        if name == "agent_onboard":
            raw_client = str(args.get("client") or "agent").strip() or "agent"
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_client.lower()).strip("-") or "agent"
            raw_id = str(args.get("agentId") or "").strip()
            aid = raw_id or f"{slug}-{uuid.uuid4().hex[:4]}"
            branch = str(args.get("branch") or "").strip() or _detect_git_branch(self.repo_dir)
            role = str(args.get("role") or "").strip()
            note = f"role={role}" if role else ""
            agent = s.register_agent(
                agent_id=aid,
                client=raw_client,
                account_label=str(args.get("accountLabel") or ""),
                branch=branch,
                capabilities=list(args.get("capabilities") or ([role] if role else [])),
                status="online",
                working_on=str(args.get("workingOn") or ""),
                note=note,
            )
            briefing = s.repo_briefing(agent_id=aid)
            deliveries = s.list_deliveries(target_agent=aid, limit=25)
            return {
                "ok": True,
                "agentId": aid,
                "agent": agent,
                "repo": str(self.repo_dir),
                "instructions": MCP_INSTRUCTIONS,
                "briefing": briefing,
                "pendingDeliveries": deliveries,
                "availableTools": [t["name"] for t in TOOLS],
            }
        if name == "agent_register":
            return s.register_agent(
                agent_id=str(args["agentId"]),
                client=str(args.get("client") or "unknown"),
                account_label=str(args.get("accountLabel") or ""),
                branch=str(args.get("branch") or ""),
                capabilities=list(args.get("capabilities") or []),
                status=str(args.get("status") or "online"),
                working_on=str(args.get("workingOn") or ""),
                note=str(args.get("note") or ""),
            )
        if name == "agent_heartbeat":
            return s.heartbeat(
                agent_id=str(args["agentId"]),
                status=args.get("status"),
                working_on=args.get("workingOn"),
                current_task_id=args.get("currentTaskId"),
                branch=args.get("branch"),
            )
        if name == "agent_list":
            return {"agents": s.list_agents()}
        if name == "repo_briefing":
            return s.repo_briefing(agent_id=str(args.get("agentId") or ""))
        if name == "task_create":
            return s.create_task(
                title=str(args["title"]),
                created_by=str(args["createdBy"]),
                description=str(args.get("description") or ""),
                assigned_to=str(args.get("assignedTo") or "unassigned"),
                priority=str(args.get("priority") or "medium"),
                paths=list(args.get("paths") or []),
                tags=list(args.get("tags") or []),
                acceptance_criteria=str(args.get("acceptanceCriteria") or ""),
                watchers=list(args.get("watchers") or []),
            )
        if name == "task_claim":
            return s.claim_task(task_id=str(args["taskId"]), agent_id=str(args["agentId"]))
        if name == "task_delegate":
            return s.delegate_task(
                task_id=str(args["taskId"]),
                from_agent=str(args["fromAgent"]),
                to_agent=str(args["toAgent"]),
                handoff_note=str(args.get("handoffNote") or ""),
            )
        if name == "task_update":
            return s.update_task(
                task_id=str(args["taskId"]),
                agent_id=str(args["agentId"]),
                status=args.get("status"),
                summary=args.get("summary"),
                files_changed=list(args.get("filesChanged") or []) if "filesChanged" in args else None,
                blocker=args.get("blocker"),
                release_claims=bool(args.get("releaseClaims", False)),
            )
        if name == "task_list":
            return {
                "tasks": s.list_tasks(
                    status=str(args.get("status") or ""),
                    assigned_to=str(args.get("assignedTo") or ""),
                    limit=int(args.get("limit") or 100),
                )
            }
        if name == "task_checkpoint":
            return s.save_checkpoint(
                task_id=str(args["taskId"]),
                agent_id=str(args["agentId"]),
                progress_pct=int(args.get("progressPct") or 0),
                completed_steps=list(args.get("completedSteps") or []),
                remaining_steps=list(args.get("remainingSteps") or []),
                current_file=str(args.get("currentFile") or ""),
                current_location=str(args.get("currentLocation") or ""),
                files_modified=list(args.get("filesModified") or []),
                next_action=str(args.get("nextAction") or ""),
                verification_state=str(args.get("verificationState") or ""),
                working_branch=str(args.get("workingBranch") or ""),
                notes=str(args.get("notes") or ""),
            )
        if name == "task_handoff_on_limit":
            return s.handoff_on_limit(
                task_id=str(args["taskId"]),
                from_agent=str(args["fromAgent"]),
                to_agent=str(args.get("toAgent") or "any"),
                limit_reason=str(args.get("limitReason") or "rate_limit"),
                progress_pct=int(args.get("progressPct") or 0),
                completed_steps=list(args.get("completedSteps") or []),
                remaining_steps=list(args.get("remainingSteps") or []),
                current_file=str(args.get("currentFile") or ""),
                current_location=str(args.get("currentLocation") or ""),
                files_modified=list(args.get("filesModified") or []),
                next_action=str(args.get("nextAction") or ""),
                verification_state=str(args.get("verificationState") or ""),
                working_branch=str(args.get("workingBranch") or ""),
                notes=str(args.get("notes") or ""),
            )
        if name == "task_resume":
            return s.resume_task(
                task_id=str(args["taskId"]),
                agent_id=str(args["agentId"]),
                ttl_minutes=int(args.get("ttlMinutes") or 30),
            )
        if name == "paths_claim":
            return s.claim_paths(
                agent_id=str(args["agentId"]),
                paths=list(args["paths"]),
                mode=str(args.get("mode") or "exclusive"),
                ttl_minutes=int(args.get("ttlMinutes") or 30),
                reason=str(args.get("reason") or ""),
            )
        if name == "paths_release":
            return s.release_paths(
                agent_id=str(args["agentId"]),
                paths=list(args["paths"]) if args.get("paths") else None,
            )
        if name == "paths_check":
            return s.check_paths(
                paths=list(args["paths"]),
                requester=str(args.get("requester") or ""),
            )
        if name == "message_send":
            return s.send_message(
                from_agent=str(args["fromAgent"]),
                to_agent=str(args.get("toAgent") or "all"),
                subject=str(args.get("subject") or ""),
                body=str(args["body"]),
                task_id=str(args.get("taskId") or ""),
                priority=str(args.get("priority") or "normal"),
            )
        if name == "message_inbox":
            return {
                "messages": s.read_inbox(
                    agent_id=str(args["agentId"]),
                    unread_only=bool(args.get("unreadOnly", True)),
                    limit=int(args.get("limit") or 50),
                )
            }
        if name == "message_ack":
            return s.ack_messages(
                agent_id=str(args["agentId"]),
                message_ids=list(args["messageIds"]),
            )
        if name == "memory_set":
            return s.set_memory(
                key=str(args["key"]),
                value=str(args["value"]),
                category=str(args.get("category") or "decision"),
                author=str(args.get("author") or "system"),
                tags=list(args.get("tags") or []),
            )
        if name == "memory_search":
            return {
                "entries": s.search_memory(
                    query=str(args.get("query") or ""),
                    category=str(args.get("category") or ""),
                    limit=int(args.get("limit") or 50),
                )
            }
        if name == "changelog_append":
            return s.append_changelog(
                agent_id=str(args["agentId"]),
                action=str(args["action"]),
                summary=str(args["summary"]),
                files=list(args.get("files") or []),
                task_id=str(args.get("taskId") or ""),
            )
        if name == "changelog_recent":
            return {
                "entries": s.recent_changelog(
                    limit=int(args.get("limit") or 30),
                    agent_id=str(args.get("agentId") or ""),
                )
            }
        if name == "task_watch":
            return s.watch_task(task_id=str(args["taskId"]), agent_id=str(args["agentId"]))
        if name == "agent_subscribe":
            return s.register_trigger(
                agent_id=str(args["agentId"]),
                webhook_url=str(args.get("webhookUrl") or ""),
                cli_cmd=str(args.get("cliCmd") or ""),
                events=list(args["events"]) if "events" in args else None,
                enabled=bool(args.get("enabled", True)),
            )
        if name == "task_await":
            return s.await_events(
                agent_id=str(args["agentId"]),
                task_id=str(args.get("taskId") or ""),
                timeout_seconds=float(args.get("timeoutSeconds") or 30.0),
                target_statuses=list(args["targetStatuses"]) if "targetStatuses" in args else None,
            )
        if name == "delivery_ack":
            return s.ack_delivery(
                agent_id=str(args["agentId"]),
                delivery_id=str(args.get("deliveryId") or ""),
                message_id=str(args.get("messageId") or ""),
            )
        if name == "delivery_list":
            return {
                "deliveries": s.list_deliveries(
                    target_agent=str(args.get("targetAgent") or ""),
                    status=str(args.get("status") or ""),
                    message_id=str(args.get("messageId") or ""),
                    limit=int(args.get("limit") or 50),
                )
            }
        raise ValueError(f"Unknown tool: {name}")


class AgentBusMcpApp:
    """MCP JSON-RPC 2.0 handler with resource subscriptions and push notifications."""

    def __init__(self, router: HybridStoreRouter) -> None:
        self.router = router
        self.subscribed_uris: set[str] = set()

    def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        return self.router.dispatch(name, args)

    def read_resource(self, uri: str) -> str:
        if uri == "agentbus://deliveries":
            return json_dumps_utf8(self.call_tool("delivery_list", {"limit": 100}), indent=2)
        if uri == "agentbus://briefing":
            return json_dumps_utf8(self.call_tool("repo_briefing", {}), indent=2)
        if uri.startswith("agentbus://inbox/"):
            target = uri[len("agentbus://inbox/") :] or "all"
            if target == "all":
                brief = self.call_tool("repo_briefing", {})
                deliveries = self.call_tool("delivery_list", {"limit": 50})
                return json_dumps_utf8({"briefing": brief, **deliveries}, indent=2)
            return json_dumps_utf8(self.call_tool("message_inbox", {"agentId": target, "unreadOnly": True}), indent=2)
        raise ValueError(f"Unknown resource URI: {uri}")

    def handle_jsonrpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if not isinstance(method, str):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}

        try:
            if method == "initialize":
                req_proto = str(params.get("protocolVersion") or SUPPORTED_PROTOCOLS[0])
                proto = req_proto if req_proto in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": True, "listChanged": False},
                            "prompts": {"listChanged": False},
                            "logging": {},
                        },
                        "serverInfo": {"name": "agent-bus", "version": __version__},
                        "instructions": MCP_INSTRUCTIONS,
                    },
                }

            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": MCP_PROMPTS}}

            if method == "prompts/get":
                pname = str(params.get("name") or "")
                pargs = dict(params.get("arguments") or {})
                if pname == "agentbus_quickstart":
                    cli_hint = str(pargs.get("client") or "<your-client>")
                    brief = self.call_tool("repo_briefing", {})
                    text = (
                        f"{MCP_INSTRUCTIONS}\n\n"
                        f"Suggested first call:\n"
                        f"`agent_onboard(client=\"{cli_hint}\", workingOn=\"Describe your task\")`\n\n"
                        f"Live repo snapshot:\n{json_dumps_utf8(brief, indent=2)}"
                    )
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "description": "AgentBus universal onboarding & live briefing",
                            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
                        },
                    }
                if pname == "agentbus_handoff":
                    text = (
                        "Before stopping or hitting a rate/token limit:\n"
                        "1. Call `task_checkpoint(taskId, agentId, progressPct, completedSteps, remainingSteps, currentFile, currentLocation, filesModified, nextAction)`.\n"
                        "2. Call `task_handoff_on_limit(taskId, fromAgent, toAgent='any', limitReason='rate_limit', ...)` to transfer locks cleanly.\n"
                        "3. Another AI resumes via `task_resume(taskId, agentId)`."
                    )
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "description": "AgentBus mid-work limit handoff checklist",
                            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
                        },
                    }
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown prompt: {pname}"}}

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": MCP_RESOURCES}}

            if method == "resources/read":
                uri = str(params.get("uri") or "")
                text = self.read_resource(uri)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]},
                }

            if method == "resources/subscribe":
                uri = str(params.get("uri") or "")
                if not uri:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "uri is required"}}
                self.subscribed_uris.add(uri)
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "resources/unsubscribe":
                uri = str(params.get("uri") or "")
                self.subscribed_uris.discard(uri)
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = dict(params.get("arguments") or {})
                try:
                    result = self.call_tool(tool_name, arguments)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json_dumps_utf8(result, indent=2)}],
                            "isError": False,
                        },
                    }
                except Exception as exc:  # noqa: BLE001
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": str(exc)}],
                            "isError": True,
                        },
                    }

            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}


def _poll_events_via_daemon_or_store(router: HybridStoreRouter, since_seq: int) -> tuple[int, list[dict[str, Any]]]:
    manifest_path = router.daemon_file
    if manifest_path.is_file():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            host = str(m.get("host") or "127.0.0.1")
            port = int(m["port"])
            token = str(m.get("token") or "")
            req = urllib.request.Request(
                f"http://{host}:{port}/api/events/poll?since={since_seq}",
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return int(data.get("latestSeq") or since_seq), list(data.get("events") or [])
        except Exception:  # noqa: BLE001
            pass
    s = router._get_direct_store()
    latest = s.latest_event_seq()
    evs = s.get_events_since(since_seq=since_seq, limit=50) if latest > since_seq else []
    return latest, evs


def _ensure_detached_daemon_async(repo_dir: Path) -> None:
    if os.environ.get("AGENTBUS_AUTO_START", "1") == "0":
        return

    def _run() -> None:
        try:
            from agent_bus.service import check_running_daemon, start_detached_daemon

            if check_running_daemon(repo_dir) is None:
                start_detached_daemon(repo_dir)
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_run, daemon=True).start()


def serve_stdio(app: AgentBusMcpApp, *, push_poll_interval: float = 0.5) -> int:
    """Run MCP server over line-delimited JSON-RPC stdio with background resource/log push."""
    configure_utf8_stdio(line_buffer_stdout=True)
    if app.router._store is None:
        _ensure_detached_daemon_async(app.router.repo_dir)
    stdout_lock = threading.Lock()
    stop_event = threading.Event()

    def _emit(payload: dict[str, Any]) -> None:
        line = json_dumps_utf8(payload) + "\n"
        with stdout_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    try:
        initial_seq, _ = _poll_events_via_daemon_or_store(app.router, 0)
    except Exception:  # noqa: BLE001
        initial_seq = 0

    def _push_loop() -> None:
        seq = initial_seq
        while not stop_event.is_set():
            try:
                latest, evs = _poll_events_via_daemon_or_store(app.router, seq)
                if evs:
                    for ev in evs:
                        seq = max(seq, int(ev["seq"]))
                        if ev.get("eventType") in {"message.sent", "ping.visible", "delivery.delivered", "task.done", "task.handoff_limit"}:
                            if app.subscribed_uris:
                                for uri in sorted(app.subscribed_uris):
                                    _emit(
                                        {
                                            "jsonrpc": "2.0",
                                            "method": "notifications/resources/updated",
                                            "params": {"uri": uri},
                                        }
                                    )
                            _emit(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "notifications/message",
                                    "params": {
                                        "level": "notice",
                                        "logger": "agent-bus",
                                        "data": ev,
                                    },
                                }
                            )
                else:
                    seq = max(seq, latest)
            except Exception:  # noqa: BLE001
                pass
            stop_event.wait(timeout=push_poll_interval)

    pusher = threading.Thread(target=_push_loop, daemon=True)
    pusher.start()
    try:
        while not stop_event.is_set():
            raw_line = sys.stdin.readline()
            if raw_line == "":
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                continue

            resp = app.handle_jsonrpc(msg)
            if resp is not None:
                _emit(resp)
    finally:
        stop_event.set()
        pusher.join(timeout=1.0)
    return 0
