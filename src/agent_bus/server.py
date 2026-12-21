"""Loopback HTTP daemon hosting Live Web Dashboard, SSE events, auto-wake dispatcher, REST tools, and /mcp."""

from __future__ import annotations

import json
import os
import secrets
import threading
import urllib.parse
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agent_bus import __version__
from agent_bus.dashboard import render_dashboard_html
from agent_bus.mcp_app import AgentBusMcpApp, HybridStoreRouter, MCP_INSTRUCTIONS, TOOLS
from agent_bus.notify import deliver_due_message, sanitized_runtime_view
from agent_bus.store import AgentBusStore
from agent_bus.utf8 import decode_bytes_utf8, json_dumps_utf8

DEFAULT_PORT_START = 47320
DEFAULT_PORT_END = 47350


def write_daemon_manifest(repo_dir: Path, *, host: str, port: int, token: str) -> Path:
    manifest_path = Path(repo_dir).resolve() / ".agentbus" / "daemon.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "host": host,
        "port": port,
        "pid": os.getpid(),
        "token": token,
        "repo": str(Path(repo_dir).resolve()),
        "version": __version__,
        "startedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    manifest_path.write_text(json_dumps_utf8(payload, indent=2), encoding="utf-8")
    return manifest_path


class AgentBusHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that cleanly tears down the background event dispatcher."""

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: Any, stop_event: threading.Event) -> None:
        super().__init__(server_address, RequestHandlerClass)
        self._stop_event = stop_event

    def server_close(self) -> None:
        self._stop_event.set()
        super().server_close()


def create_http_server(
    repo_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT_START,
    auth_token: str | None = None,
    require_auth: bool = True,
    retry_delay_seconds: float | None = None,
) -> tuple[AgentBusHTTPServer, str, AgentBusStore, Path]:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Refusing non-loopback bind host '{host}'; AgentBus enforces loopback-only binding.")

    store = AgentBusStore(repo_dir)
    router = HybridStoreRouter(repo_dir, direct_store=store)
    mcp_app = AgentBusMcpApp(router)
    token = (auth_token if auth_token is not None else secrets.token_hex(24)) if require_auth else ""
    dashboard_html = render_dashboard_html(token).encode("utf-8")
    stop_event = threading.Event()
    retry_env = os.environ.get("AGENTBUS_RETRY_DELAY_S", "").strip()
    fixed_retry_s = retry_delay_seconds if retry_delay_seconds is not None else (float(retry_env) if retry_env else None)

    def _deliver_worker(delivery: dict[str, Any], triggers: list[dict[str, Any]]) -> None:
        if stop_event.is_set():
            return
        try:
            ok, channel, response, error = deliver_due_message(store, delivery, triggers)
            store.record_delivery_attempt(
                delivery["deliveryId"],
                success=ok,
                channel=channel,
                response=response,
                error=error,
                retry_delay_seconds=fixed_retry_s,
            )
        except Exception as exc:  # noqa: BLE001
            try:
                store.record_delivery_attempt(
                    delivery["deliveryId"],
                    success=False,
                    channel=delivery.get("channel") or "bus",
                    error=str(exc),
                    retry_delay_seconds=fixed_retry_s,
                )
            except Exception:
                pass

    def _dispatcher_loop() -> None:
        cursor = store.latest_event_seq()
        while not stop_event.is_set():
            try:
                due = store.claim_due_deliveries(limit=25)
                if due:
                    triggers = store.list_triggers()
                    for item in due:
                        threading.Thread(
                            target=_deliver_worker,
                            args=(item, triggers),
                            daemon=True,
                        ).start()

                events = store.get_events_since(since_seq=cursor, limit=50)
                if events:
                    triggers = store.list_triggers()
                    for ev in events:
                        cursor = max(cursor, int(ev["seq"]))
                        ev_type = str(ev.get("eventType") or "")
                        if ev_type not in {"task.done", "task.in_review", "task.blocked", "task.handoff_limit"}:
                            continue
                        # Auto-pinged agents already get a message_deliveries row (handled with retries above);
                        # only fire here for wildcard/extra subscribers not covered by autoPingedAgents.
                        ev_payload = ev.get("payload") or {}
                        pinged = set(ev_payload.get("autoPingedAgents") or [])
                        to_raw = str(ev.get("toAgent") or "")
                        targets = {t.strip() for t in to_raw.split(",") if t.strip()}
                        for trig in triggers:
                            if not trig.get("enabled"):
                                continue
                            aid = str(trig["agentId"])
                            if aid == ev.get("fromAgent") or aid in pinged:
                                continue
                            allowed = set(trig.get("events") or [])
                            if allowed and ev_type not in allowed:
                                continue
                            if aid in targets or "all" in targets or "*" in targets:
                                synthetic_delivery = {
                                    "deliveryId": f"E-{ev['seq']}",
                                    "messageId": f"EV-{ev['seq']}",
                                    "targetAgent": aid,
                                    "fromAgent": ev.get("fromAgent") or "unknown",
                                    "taskId": ev.get("taskId") or "",
                                    "subject": f"[AUTO-PING] Task {ev.get('taskId') or ''} -> {ev_type.split('.', 1)[1]}: {ev_payload.get('title') or ''}".strip(),
                                    "body": json_dumps_utf8(ev_payload),
                                    "attemptCount": 1,
                                }
                                threading.Thread(
                                    target=deliver_due_message,
                                    args=(store, synthetic_delivery, [trig]),
                                    daemon=True,
                                ).start()
            except Exception:
                pass
            with store._event_cv:
                store._event_cv.wait(timeout=0.25)

    threading.Thread(target=_dispatcher_loop, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json_dumps_utf8(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self, *, allow_query_token: bool = False) -> bool:
            if not token:
                return True
            if self.headers.get("Authorization") == f"Bearer {token}":
                return True
            if allow_query_token and "?" in self.path:
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                if qs.get("token", [""])[0] == token:
                    return True
            return False

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            text = decode_bytes_utf8(raw, content_type=self.headers.get("Content-Type") or "")
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/" or path == "/dashboard":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(dashboard_html)))
                self.end_headers()
                self.wfile.write(dashboard_html)
                return

            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "agent-bus",
                        "version": __version__,
                        "pid": os.getpid(),
                        "port": self.server.server_address[1],
                        "repo": str(store.repo_dir),
                        "runtimeBindings": sanitized_runtime_view(store.repo_dir),
                    },
                )
                return

            if path == "/.well-known/agent-bus.json":
                actual_port = self.server.server_address[1]
                base = f"http://{host}:{actual_port}"
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "service": "agent-bus",
                        "version": __version__,
                        "repo": str(store.repo_dir),
                        "repoName": store.repo_dir.name,
                        "auth": {
                            "type": "bearer" if token else "none",
                            "manifestFile": str(store.repo_dir / ".agentbus" / "daemon.json"),
                        },
                        "endpoints": {
                            "dashboard": f"{base}/",
                            "health": f"{base}/api/health",
                            "mcpHttp": f"{base}/mcp",
                            "toolsBase": f"{base}/api/tool/",
                            "eventsSse": f"{base}/api/events",
                            "guide": f"{base}/guide",
                        },
                        "stdioMcp": {
                            "command": "agent-bus",
                            "args": ["mcp", "--repo", str(store.repo_dir)],
                        },
                        "quickstart": {
                            "tool": "agent_onboard",
                            "arguments": {"client": "<your-client>", "workingOn": "<your task>"},
                            "instructions": MCP_INSTRUCTIONS,
                        },
                        "toolsCount": len(TOOLS),
                    },
                )
                return

            if path in {"/guide", "/llms.txt"}:
                actual_port = self.server.server_address[1]
                base = f"http://{host}:{actual_port}"
                guide_md = (
                    f"# AgentBus Universal AI Onboarding Guide (`{store.repo_dir.name}`)\n\n"
                    f"- **Version:** `{__version__}`\n"
                    f"- **Repository:** `{store.repo_dir}`\n"
                    f"- **MCP Streamable HTTP:** `{base}/mcp`\n"
                    f"- **REST Tool Endpoint:** `POST {base}/api/tool/<toolName>`\n"
                    f"- **Dashboard:** `{base}/`\n"
                    f"- **Stdio MCP Command:** `agent-bus mcp --repo \"{store.repo_dir}\"`\n\n"
                    "## Authentication\n"
                    f"Read the local Bearer token from `{store.repo_dir / '.agentbus' / 'daemon.json'}` (`token` field) and send `Authorization: Bearer <token>` on `/mcp`, `/api/tool/*`, `/api/snapshot`, `/api/events`.\n\n"
                    "## Step 1: Self-Register & Onboard\n"
                    "Call MCP tool `agent_onboard` (zero required arguments!) or REST:\n"
                    "```json\n"
                    "POST /api/tool/agent_onboard\n"
                    '{"client": "your-ai-name", "role": "engineer", "workingOn": "Describe task"}\n'
                    "```\n\n"
                    f"{MCP_INSTRUCTIONS}\n\n"
                    "## Available Tools\n"
                    + "\n".join(f"- `{t['name']}`: {t['description']}" for t in TOOLS)
                    + "\n"
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(guide_md)))
                self.end_headers()
                self.wfile.write(guide_md)
                return

            if path == "/mcp":
                if not self._authorized(allow_query_token=True):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                seq = store.latest_event_seq()
                try:
                    hello = {
                        "jsonrpc": "2.0",
                        "method": "notifications/message",
                        "params": {"level": "info", "logger": "agent-bus", "data": {"ready": True, "seq": seq}},
                    }
                    self.wfile.write(f"event: message\ndata: {json.dumps(hello)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not stop_event.is_set():
                        evs = store.get_events_since(since_seq=seq, limit=50)
                        if evs:
                            for ev in evs:
                                seq = max(seq, int(ev["seq"]))
                                payload = {
                                    "jsonrpc": "2.0",
                                    "method": "notifications/resources/updated",
                                    "params": {"uri": "agentbus://inbox/all", "event": ev},
                                }
                                self.wfile.write(f"event: message\ndata: {json_dumps_utf8(payload)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        with store._event_cv:
                            store._event_cv.wait(timeout=1.0)
                except (OSError, BrokenPipeError):
                    return
                return

            if path == "/api/deliveries":
                if not self._authorized():
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "deliveries": store.list_deliveries(
                            target_agent=qs.get("target", [""])[0],
                            status=qs.get("status", [""])[0],
                            message_id=qs.get("messageId", [""])[0],
                            limit=int(qs.get("limit", ["100"])[0] or "100"),
                        )
                    },
                )
                return

            if path == "/api/snapshot":
                if not self._authorized():
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                self._send_json(HTTPStatus.OK, store.snapshot())
                return

            if path == "/api/events/poll":
                if not self._authorized():
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                since = int(qs.get("since", ["0"])[0] or "0")
                events = store.get_events_since(since_seq=since, limit=100)
                self._send_json(HTTPStatus.OK, {"latestSeq": store.latest_event_seq(), "events": events})
                return

            if path == "/api/events":
                if not self._authorized(allow_query_token=True):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                seq = int(qs.get("since", [str(store.latest_event_seq())])[0] or "0")
                try:
                    self.wfile.write(f"event: ready\ndata: {json.dumps({'seq': seq})}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not stop_event.is_set():
                        evs = store.get_events_since(since_seq=seq, limit=50)
                        if evs:
                            for ev in evs:
                                seq = max(seq, int(ev["seq"]))
                                chunk = f"id: {seq}\nevent: {ev['eventType']}\ndata: {json_dumps_utf8(ev)}\n\n"
                                self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                        with store._event_cv:
                            store._event_cv.wait(timeout=1.0)
                except (OSError, BrokenPipeError):
                    return
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            if not self._authorized():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                return
            if path == "/mcp":
                self._send_json(HTTPStatus.OK, {"ok": True, "closed": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if not self._authorized():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                return

            if path == "/mcp":
                try:
                    msg = self._read_json_body()
                except Exception as exc:  # noqa: BLE001
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
                    )
                    return
                resp = mcp_app.handle_jsonrpc(msg)
                if resp is None:
                    self.send_response(HTTPStatus.ACCEPTED)
                    self.end_headers()
                    return
                self._send_json(HTTPStatus.OK, resp)
                return

            if path.startswith("/api/tool/"):
                tool_name = path[len("/api/tool/") :]
                try:
                    args = self._read_json_body()
                    res = router.dispatch(tool_name, args)
                    self._send_json(HTTPStatus.OK, {"ok": True, "result": res})
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0]
            if not self._authorized():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                return
            if path == "/mcp":
                self._send_json(HTTPStatus.OK, {"ok": True, "closed": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    srv: AgentBusHTTPServer | None = None
    if port == 0:
        srv = AgentBusHTTPServer((host, 0), Handler, stop_event)
    else:
        for candidate_port in range(port, DEFAULT_PORT_END + 1):
            try:
                srv = AgentBusHTTPServer((host, candidate_port), Handler, stop_event)
                break
            except OSError:
                continue
    if srv is None:
        stop_event.set()
        store.close()
        raise RuntimeError(f"Could not bind AgentBus daemon on {host}:{port}..{DEFAULT_PORT_END}")

    actual_port = srv.server_address[1]
    manifest_path = write_daemon_manifest(repo_dir, host=host, port=actual_port, token=token)
    return srv, token, store, manifest_path
