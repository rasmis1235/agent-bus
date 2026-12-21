"""Cross-client live notification hooks, active session wake adapters, and runtime bindings."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_bus.store import AgentBusStore
from agent_bus.utf8 import json_dumps_utf8, utf8_subprocess_env

RUNTIME_FILE = "runtime.json"
HOOK_SEEN_FILE = "hook_seen.json"
CLIENT_ALIASES: dict[str, tuple[str, ...]] = {
    "antigravity": ("antigravity", "agy"),
    "codex": ("codex", "chatgpt", "openai"),
    "claude": ("claude", "fclaude", "anthropic"),
    "cursor": ("cursor",),
}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _split_cmd(raw: str) -> list[str]:
    tokens = shlex.split(raw, posix=(sys.platform != "win32"))
    return [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
        for tok in tokens
    ]


def _restrict_permissions(path: Path) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json_file(path: Path, data: dict[str, Any], *, restrict: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if restrict:
        _restrict_permissions(path)


def runtime_path(repo_dir: Path) -> Path:
    return Path(repo_dir).resolve() / ".agentbus" / RUNTIME_FILE


def load_runtime(repo_dir: Path) -> dict[str, Any]:
    return _read_json_file(runtime_path(repo_dir))


def update_runtime(repo_dir: Path, client: str, updates: dict[str, Any]) -> dict[str, Any]:
    """Safely merge client wake/session bindings into .agentbus/runtime.json (gitignored)."""
    path = runtime_path(repo_dir)
    data = _read_json_file(path)
    section = data.get(client)
    if not isinstance(section, dict):
        section = {}
    for k, v in updates.items():
        if v is not None and v != "":
            section[k] = v
    section["updatedAt"] = _utc_iso()
    data[client] = section
    _write_json_file(path, data, restrict=True)
    return data


def sanitized_runtime_view(repo_dir: Path) -> dict[str, Any]:
    """Return runtime wake readiness without exposing secret tokens over HTTP/snapshots."""
    rt = load_runtime(repo_dir)
    out: dict[str, Any] = {}
    for client, section in rt.items():
        if not isinstance(section, dict):
            continue
        cleaned: dict[str, Any] = {}
        for k, v in section.items():
            if "token" in k.lower() or "secret" in k.lower() or "key" in k.lower():
                cleaned[f"has{k[:1].upper()}{k[1:]}"] = bool(v)
            else:
                cleaned[k] = v
        out[client] = cleaned
    return out


def _workspace_matches(repo_dir: Path, workspace_paths: Any) -> bool:
    """Return True if workspace_paths is omitted or includes repo_dir."""
    if not isinstance(workspace_paths, list) or not workspace_paths:
        return True
    try:
        repo_resolved = Path(repo_dir).resolve()
    except OSError:
        repo_resolved = Path(repo_dir)
    repo_norm = str(repo_resolved).replace("\\", "/").rstrip("/").lower()
    for wp in workspace_paths:
        if not isinstance(wp, str) or not wp.strip():
            continue
        try:
            wp_resolved = Path(wp).resolve()
        except OSError:
            wp_resolved = Path(wp)
        wp_norm = str(wp_resolved).replace("\\", "/").rstrip("/").lower()
        if wp_norm == repo_norm:
            return True
    return False


def _record_runtime_from_hook(repo_dir: Path, client: str, payload: dict[str, Any]) -> bool:
    """Capture active client session metadata; return False if event belongs to another workspace."""
    in_repo = _workspace_matches(repo_dir, payload.get("workspacePaths"))
    if client == "antigravity":
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not in_repo:
            return False
        updates: dict[str, Any] = {
            "lsAddress": ls_addr,
            "csrfToken": csrf,
            "projectId": os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip(),
            "conversationId": str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip(),
        }
        if ls_addr and csrf:
            updates["autoWake"] = True
        if any(updates.values()):
            update_runtime(repo_dir, "antigravity", updates)
    elif client == "codex":
        if not in_repo:
            return False
        tid = str(payload.get("thread_id") or payload.get("threadId") or payload.get("session_id") or "").strip()
        if tid:
            update_runtime(repo_dir, "codex", {"threadId": tid, "autoWake": True})
    elif client == "claude":
        if not in_repo:
            return False
        sid = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
        if sid:
            update_runtime(repo_dir, "claude", {"sessionId": sid, "autoWake": True})
    return in_repo


def find_codex_binary() -> str | None:
    """Locate a Codex binary supporting `codex queue`, preferring Codex Desktop's CLI on Windows."""
    if os.name == "nt":
        # 1. Check $CODEX_HOME/config.toml CODEX_CLI_PATH (WindowsApps ACL hides directory globbing)
        codex_cfg = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "config.toml"
        if codex_cfg.is_file():
            try:
                raw = codex_cfg.read_text(encoding="utf-8-sig")
                for line in raw.splitlines():
                    if "CODEX_CLI_PATH" in line and "=" in line:
                        cand = line.split("=", 1)[1].strip().strip("'\"").replace("\\\\", "\\")
                        if cand and Path(cand).is_file():
                            return cand
            except OSError:
                pass
        # 2. Query AppX package location if installed from Microsoft Store
        try:
            ps = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-AppxPackage OpenAI.Codex -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty InstallLocation)",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4,
            )
            install_loc = ps.stdout.strip()
            if install_loc:
                cand_exe = Path(install_loc) / "app" / "resources" / "codex.exe"
                if cand_exe.is_file():
                    return str(cand_exe)
        except Exception:  # noqa: BLE001
            pass
    return shutil.which("codex")


def discover_codex_thread(repo_dir: Path, *, codex_home: Path | None = None) -> str | None:
    """Find the most recently updated Codex thread matching this repository path."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    db_path = home / "state_5.sqlite"
    if not db_path.is_file():
        return None
    repo_norm = str(Path(repo_dir).resolve()).replace("/", "\\").lower()
    repo_name = Path(repo_dir).resolve().name.lower()
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT id, cwd, title FROM threads ORDER BY updated_at DESC LIMIT 25"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None

    for tid, cwd, _title in rows:
        cwd_clean = str(cwd or "").removeprefix("\\\\?\\").replace("/", "\\").rstrip("\\").lower()
        if cwd_clean == repo_norm:
            return str(tid)
    for tid, _cwd, title in rows:
        if repo_name and len(repo_name) >= 4 and repo_name in str(title or "").lower():
            return str(tid)
    return None


def _matching_agent_ids(store: AgentBusStore, client: str, explicit_agent: str = "") -> list[str]:
    if explicit_agent.strip():
        return [explicit_agent.strip()]
    prefixes = CLIENT_ALIASES.get(client.lower(), (client.lower(),))
    matches: list[str] = []
    for ag in store.list_agents():
        aid = str(ag["agentId"])
        cli = str(ag.get("client") or "").lower()
        low_id = aid.lower()
        if cli in prefixes or any(low_id == p or low_id.startswith(p + "-") or low_id.startswith(p + "_") for p in prefixes):
            matches.append(aid)
    if not matches:
        matches.append(client.lower())
    return matches


def _pending_messages_for_client(store: AgentBusStore, agent_ids: list[str]) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    collected: list[dict[str, Any]] = []
    for aid in agent_ids:
        for msg in store.read_inbox(agent_id=aid, unread_only=True, limit=25):
            mid = str(msg["messageId"])
            if mid not in seen_ids:
                seen_ids.add(mid)
                collected.append(msg)
    return collected


def _mark_hook_delivered(store: AgentBusStore, agent_ids: list[str], messages: list[dict[str, Any]], channel: str) -> None:
    msg_ids = {str(m["messageId"]) for m in messages}
    claimed = store.claim_due_deliveries(limit=100)
    for d in claimed:
        if d["messageId"] in msg_ids and (d["targetAgent"] in agent_ids or d["targetAgent"] == "all"):
            store.record_delivery_attempt(
                d["deliveryId"],
                success=True,
                channel=channel,
                response="Delivered to active session hook",
            )


def _format_ping_banner(messages: list[dict[str, Any]], target_agents: list[str]) -> str:
    lines = [
        f"[AGENTBUS AUTO-PING for {', '.join(target_agents)}] You have {len(messages)} incoming unacknowledged message(s):"
    ]
    for msg in messages[:6]:
        subj = f" ({msg['subject']})" if msg.get("subject") else ""
        snippet = str(msg.get("body") or "").strip().replace("\n", " ")[:220]
        lines.append(
            f"- {msg['messageId']} from '{msg['fromAgent']}'{subj} [priority={msg.get('priority', 'normal')}]: {snippet}"
        )
    lines.append(
        "Process these now and call `message_ack(agentId=..., messageIds=[...])` once handled."
    )
    return "\n".join(lines)


def evaluate_hook(
    repo_dir: Path,
    *,
    client: str,
    event: str,
    raw_stdin: str = "",
    agent_id: str = "",
) -> dict[str, Any]:
    """Evaluate a client lifecycle hook and return native JSON context injection / continue directive."""
    resolved_repo = Path(repo_dir).resolve()
    payload: dict[str, Any] = {}
    if raw_stdin.strip():
        try:
            loaded = json.loads(raw_stdin)
            if isinstance(loaded, dict):
                payload = loaded
        except json.JSONDecodeError:
            payload = {}

    if not _record_runtime_from_hook(resolved_repo, client, payload):
        return {}

    if client == "antigravity" and event == "Stop" and payload.get("continuationActive"):
        return {}

    session_key = str(
        payload.get("conversationId")
        or payload.get("session_id")
        or payload.get("thread_id")
        or f"{client}-default"
    )
    seen_path = resolved_repo / ".agentbus" / HOOK_SEEN_FILE
    seen_state = _read_json_file(seen_path)
    session_seen = seen_state.get(session_key)
    if not isinstance(session_seen, dict):
        session_seen = {"prompt": [], "stop": []}

    store = AgentBusStore(resolved_repo)
    try:
        targets = _matching_agent_ids(store, client, agent_id)
        unread = _pending_messages_for_client(store, targets)
        if not unread:
            return {}

        bucket = "stop" if event == "Stop" else "prompt"
        already = set(session_seen.get(bucket) or [])
        fresh = [m for m in unread if str(m["messageId"]) not in already]
        if not fresh:
            return {}

        banner = _format_ping_banner(fresh, targets)
        session_seen[bucket] = list(already | {str(m["messageId"]) for m in fresh})[-100:]
        seen_state[session_key] = session_seen
        _write_json_file(seen_path, seen_state)

        _mark_hook_delivered(store, targets, fresh, channel=f"hook:{client}:{event}")
    finally:
        store.close()

    if client == "antigravity":
        if event == "Stop":
            return {"decision": "continue", "reason": banner}
        return {"injectSteps": [{"systemMessage": {"systemMessage": banner}}]}

    # Codex and Claude Code hook JSON output schemas
    if event == "Stop":
        return {"decision": "block", "reason": banner}
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": banner,
        }
    }


def _wake_codex_thread(repo_dir: Path, delivery: dict[str, Any], runtime: dict[str, Any]) -> tuple[bool, str, str]:
    codex_rt = runtime.get("codex") if isinstance(runtime.get("codex"), dict) else {}
    thread_id = str(codex_rt.get("threadId") or "").strip() or (discover_codex_thread(repo_dir) or "")
    if not thread_id:
        return False, "", "No active Codex thread ID bound or discovered"
    codex_bin = str(codex_rt.get("codexBin") or "").strip() or find_codex_binary()
    if not codex_bin:
        return False, "", "Codex CLI binary not found"

    ping_text = (
        f"[AGENTBUS PING {delivery['messageId']}] From '{delivery['fromAgent']}' -> '{delivery['targetAgent']}': "
        f"{delivery.get('subject') or 'Message'} — {delivery.get('body')}\n"
        f"(Call message_ack(agentId='{delivery['targetAgent']}', messageIds=['{delivery['messageId']}']) once processed.)"
    )
    try:
        proc = subprocess.run(
            [codex_bin, "queue", "--thread", thread_id, "--message", ping_text, "--resume"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=utf8_subprocess_env(),
            timeout=15,
        )
        if proc.returncode == 0:
            return True, f"codex queue --resume -> thread {thread_id}", ""
        err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        return False, "", f"codex queue failed: {err}"
    except Exception as exc:  # noqa: BLE001
        return False, "", f"codex queue exception: {exc}"


def _agy_rpc(ls_addr: str, csrf: str, method: str, body: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        f"http://{ls_addr}/product.v1.ConversationService/{method}",
        data=json_dumps_utf8(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def _wake_antigravity_conversation(repo_dir: Path, delivery: dict[str, Any], runtime: dict[str, Any]) -> tuple[bool, str, str]:
    agy_rt = runtime.get("antigravity") if isinstance(runtime.get("antigravity"), dict) else {}
    ls_addr = str(agy_rt.get("lsAddress") or "").strip()
    csrf = str(agy_rt.get("csrfToken") or "").strip()
    if not ls_addr or not csrf:
        return False, "", "Antigravity ConversationService runtime not bound"

    project_id = str(agy_rt.get("projectId") or "").strip()
    conv_id = str(agy_rt.get("conversationId") or "").strip()

    # Check if an Antigravity turn is already running in this project; if so, hooks deliver in-turn.
    try:
        if project_id:
            convs = _agy_rpc(ls_addr, csrf, "ListConversations", {"projectId": project_id, "pageSize": 5})
            for c in convs.get("conversations") or []:
                st = str((c.get("state") or {}).get("runState") or "")
                if st == "RUN_STATE_RUNNING":
                    return True, f"antigravity_hook:active_turn ({c.get('id', '')})", ""
        elif conv_id:
            c = _agy_rpc(ls_addr, csrf, "GetConversation", {"conversationId": conv_id})
            if str((c.get("state") or {}).get("runState") or "") == "RUN_STATE_RUNNING":
                return True, f"antigravity_hook:active_turn ({conv_id})", ""
    except Exception:  # noqa: BLE001
        pass

    payload: dict[str, Any] = {
        "title": f"AgentBus Ping: {delivery.get('subject') or delivery['messageId']}",
        "tags": ["agent-bus", "auto-ping"],
        "prompt": [
            {
                "text": (
                    f"[AGENTBUS AUTO-PING {delivery['messageId']}] Target: '{delivery['targetAgent']}' | From: '{delivery['fromAgent']}'\n"
                    f"Repository: {repo_dir}\n"
                    f"Subject: {delivery.get('subject')}\n"
                    f"Message:\n{delivery.get('body')}\n\n"
                    f"Instructions: Handle this message on AgentBus (call `repo_briefing(agentId='{delivery['targetAgent']}')`), "
                    f"reply if requested using `message_send`, and acknowledge receipt via "
                    f"`message_ack(agentId='{delivery['targetAgent']}', messageIds=['{delivery['messageId']}'])`."
                )
            }
        ],
    }
    if project_id:
        payload["projectId"] = project_id

    try:
        created = _agy_rpc(ls_addr, csrf, "CreateConversation", payload)
        new_id = str((created.get("conversation") or {}).get("id") or "")
        return True, f"antigravity CreateConversation ({new_id or 'ok'})", ""
    except Exception as exc:  # noqa: BLE001
        return False, "", f"ConversationService wake failed: {exc}"


def _wake_claude_session(repo_dir: Path, delivery: dict[str, Any], runtime: dict[str, Any]) -> tuple[bool, str, str]:
    cl_rt = runtime.get("claude") if isinstance(runtime.get("claude"), dict) else {}
    sid = str(cl_rt.get("sessionId") or "").strip()
    if not sid:
        return False, "", "Claude sessionId not bound"
    bin_path = str(cl_rt.get("claudeBin") or "").strip() or shutil.which("claude")
    if not bin_path:
        return False, "", "Claude CLI binary not found"
    ping_text = (
        f"[AGENTBUS PING {delivery['messageId']}] From '{delivery['fromAgent']}': "
        f"{delivery.get('subject')} — {delivery.get('body')}. Call message_ack once processed."
    )
    try:
        proc = subprocess.run(
            [bin_path, "-p", "--resume", sid, ping_text],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=utf8_subprocess_env(),
            timeout=30,
        )
        if proc.returncode == 0:
            return True, f"claude -p --resume {sid}", ""
        err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        return False, "", f"claude resume failed: {err}"
    except Exception as exc:  # noqa: BLE001
        return False, "", f"claude resume exception: {exc}"


def _send_webhook(repo_dir: Path, url: str, delivery: dict[str, Any]) -> tuple[bool, str, str]:
    subj = str(delivery.get("subject") or "")
    inferred_type = "message.sent"
    if subj.startswith("[AUTO-PING] Task ") and " -> " in subj:
        status_part = subj.split(" -> ", 1)[1].split(":", 1)[0].strip()
        if status_part:
            inferred_type = f"task.{status_part}"
    body = json_dumps_utf8(
        {
            "repo": str(repo_dir),
            "deliveryId": delivery["deliveryId"],
            "messageId": delivery["messageId"],
            "targetAgent": delivery["targetAgent"],
            "fromAgent": delivery["fromAgent"],
            "taskId": delivery.get("taskId") or "",
            "subject": subj,
            "body": delivery.get("body") or "",
            "attempt": delivery.get("attemptCount", 1),
            "event": {
                "eventType": inferred_type,
                "taskId": delivery.get("taskId") or "",
                "fromAgent": delivery["fromAgent"],
                "toAgent": delivery["targetAgent"],
                "payload": {"subject": subj, "body": delivery.get("body") or ""},
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            if 200 <= resp.status < 300:
                return True, f"HTTP {resp.status}", ""
            return False, "", f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, "", f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        return False, "", str(exc)


def _run_cli_trigger(repo_dir: Path, cli_cmd: str, delivery: dict[str, Any]) -> tuple[bool, str, str]:
    prompt_msg = (
        f"[AgentBus AUTO-PING for {delivery['targetAgent']}]\n"
        f"Message: {delivery['messageId']} from '{delivery['fromAgent']}' (taskId={delivery.get('taskId')})\n"
        f"Subject: {delivery.get('subject')}\n"
        f"Body: {delivery.get('body')}\n"
        f"Call message_ack(agentId='{delivery['targetAgent']}', messageIds=['{delivery['messageId']}']) once handled."
    )
    try:
        tokens = _split_cmd(cli_cmd)
        env = utf8_subprocess_env()
        if "{prompt}" in tokens:
            exec_tokens = [prompt_msg if t == "{prompt}" else t for t in tokens]
            proc = subprocess.run(
                exec_tokens, cwd=repo_dir, text=True, encoding="utf-8", errors="replace", env=env, capture_output=True, timeout=120
            )
        else:
            proc = subprocess.run(
                tokens, cwd=repo_dir, input=prompt_msg, text=True, encoding="utf-8", errors="replace", env=env, capture_output=True, timeout=120
            )
        if proc.returncode == 0:
            return True, f"cli exit=0 ({proc.stdout.strip()[:120]})", ""
        err = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        return False, "", f"cli exit={proc.returncode}: {err}"
    except Exception as exc:  # noqa: BLE001
        return False, "", str(exc)


def deliver_due_message(
    store: AgentBusStore,
    delivery: dict[str, Any],
    triggers: list[dict[str, Any]],
) -> tuple[bool, str, str, str]:
    """Dispatch a single due message delivery across registered triggers or native client wakes."""
    target = str(delivery["targetAgent"])
    repo_dir = store.repo_dir
    matched_triggers = [
        t
        for t in triggers
        if t.get("enabled")
        and (t["agentId"] == target or t["agentId"] in {"all", "*"})
        and t["agentId"] != delivery.get("fromAgent")
    ]

    # 1. Explicit triggers registered via agent_subscribe (webhooks / CLI wake commands)
    if matched_triggers:
        errors: list[str] = []
        responses: list[str] = []
        channels: list[str] = []
        for trig in matched_triggers:
            wh = str(trig.get("webhookUrl") or "").strip()
            cmd = str(trig.get("cliCmd") or "").strip()
            if wh:
                ok, detail, err = _send_webhook(repo_dir, wh, delivery)
                channels.append("webhook")
                if ok:
                    responses.append(detail)
                else:
                    errors.append(err)
            if cmd:
                ok, detail, err = _run_cli_trigger(repo_dir, cmd, delivery)
                channels.append("cli")
                if ok:
                    responses.append(detail)
                else:
                    errors.append(err)
        if errors:
            return False, "+".join(channels) or "trigger", "; ".join(responses), "; ".join(errors)
        return True, "+".join(channels) or "trigger", "; ".join(responses), ""

    # 2. Native out-of-band session wake adapters when enabled/bound in .agentbus/runtime.json
    runtime = load_runtime(repo_dir)
    low_target = target.lower()

    if any(tok in low_target for tok in CLIENT_ALIASES["codex"]):
        codex_cfg = runtime.get("codex") if isinstance(runtime.get("codex"), dict) else {}
        if codex_cfg.get("autoWake") or codex_cfg.get("threadId"):
            ok, detail, err = _wake_codex_thread(repo_dir, delivery, runtime)
            if ok:
                return True, "codex_queue", detail, ""
            if codex_cfg.get("strictWake"):
                return False, "codex_queue", "", err

    if any(tok in low_target for tok in CLIENT_ALIASES["antigravity"]):
        agy_cfg = runtime.get("antigravity") if isinstance(runtime.get("antigravity"), dict) else {}
        wake_enabled = agy_cfg.get("autoWake")
        if wake_enabled is None:
            wake_enabled = agy_cfg.get("autoSpawnConversation")
        if wake_enabled is None:
            wake_enabled = bool(agy_cfg.get("lsAddress") and agy_cfg.get("csrfToken"))
        if wake_enabled:
            ok, detail, err = _wake_antigravity_conversation(repo_dir, delivery, runtime)
            if ok:
                return True, "antigravity_conversation", detail, ""
            if agy_cfg.get("strictWake"):
                return False, "antigravity_conversation", "", err

    if any(tok in low_target for tok in CLIENT_ALIASES["claude"]):
        cl_cfg = runtime.get("claude") if isinstance(runtime.get("claude"), dict) else {}
        if cl_cfg.get("autoWake") and cl_cfg.get("sessionId"):
            ok, detail, err = _wake_claude_session(repo_dir, delivery, runtime)
            if ok:
                return True, "claude_resume", detail, ""
            if cl_cfg.get("strictWake"):
                return False, "claude_resume", "", err

    # 3. Default live SSE + MCP resource push + hook injection channel
    return True, "sse+hook", "Published to live SSE dashboard, MCP subscribers & client hooks", ""
