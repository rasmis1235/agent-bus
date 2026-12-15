"""Loopback HTTP daemon hosting Live Web Dashboard, SSE events, auto-wake dispatcher, REST tools, and /mcp."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from agent_bus import __version__
from agent_bus.dashboard import render_dashboard_html
from agent_bus.mcp_app import AgentBusMcpApp, HybridStoreRouter
from agent_bus.store import AgentBusStore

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
    manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return manifest_path


def _split_cmd(raw: str) -> list[str]:
    tokens = shlex.split(raw, posix=(sys.platform != "win32"))
    return [
        tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
        for tok in tokens
    ]


def _fire_trigger_async(store: AgentBusStore, trigger: dict[str, Any], event: dict[str, Any]) -> None:
    """Invoke webhook or CLI auto-wake command in a worker thread so event dispatching never blocks."""

    def _run() -> None:
        webhook = str(trigger.get("webhookUrl") or "").strip()
        cli_cmd = str(trigger.get("cliCmd") or "").strip()
        aid = str(trigger["agentId"])
        if webhook:
            try:
                body = json.dumps({"repo": str(store.repo_dir), "targetAgent": aid, "event": event}).encode("utf-8")
                req = urllib.request.Request(
                    webhook,
                    data=body,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5.0):
                    pass
                store.append_changelog(
                    agent_id="agent-bus",
                    action="auto_ping.webhook",
                    summary=f"Auto-pinged '{aid}' webhook for {event['eventType']}",
                    task_id=str(event.get("taskId") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                store.append_changelog(
                    agent_id="agent-bus",
                    action="auto_ping.webhook_failed",
                    summary=f"Webhook ping to '{aid}' failed: {exc}",
                    task_id=str(event.get("taskId") or ""),
                )

        if cli_cmd:
            prompt_msg = (
                f"[AgentBus AUTO-PING for {aid}]\n"
                f"Event: {event['eventType']} from '{event.get('fromAgent')}' (taskId={event.get('taskId')})\n"
                f"Payload: {json.dumps(event.get('payload') or {})}\n"
                f"Check repo_briefing(agentId='{aid}') on {store.repo_dir} to review or continue."
            )
            try:
                tokens = _split_cmd(cli_cmd)
                if "{prompt}" in tokens:
                    cmd_exec = [prompt_msg if t == "{prompt}" else t for t in tokens]
                    proc = subprocess.run(cmd_exec, cwd=store.repo_dir, text=True, capture_output=True, timeout=120)
                else:
                    proc = subprocess.run(tokens, cwd=store.repo_dir, input=prompt_msg, text=True, capture_output=True, timeout=120)
                store.append_changelog(
                    agent_id="agent-bus",
                    action="auto_ping.cli_woken",
                    summary=f"Auto-woke '{aid}' CLI (exit={proc.returncode}) for {event['eventType']}",
                    task_id=str(event.get("taskId") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                store.append_changelog(
                    agent_id="agent-bus",
                    action="auto_ping.cli_failed",
                    summary=f"Auto-wake CLI for '{aid}' failed: {exc}",
                    task_id=str(event.get("taskId") or ""),
                )

    threading.Thread(target=_run, daemon=True).start()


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
) -> tuple[AgentBusHTTPServer, str, AgentBusStore, Path]:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Refusing non-loopback bind host '{host}'; AgentBus enforces loopback-only binding.")

    store = AgentBusStore(repo_dir)
    router = HybridStoreRouter(repo_dir, direct_store=store)
    mcp_app = AgentBusMcpApp(router)
    token = (auth_token if auth_token is not None else secrets.token_hex(24)) if require_auth else ""
    dashboard_html = render_dashboard_html(token).encode("utf-8")
    stop_event = threading.Event()

    def _dispatcher_loop() -> None:
        cursor = store.latest_event_seq()
        while not stop_event.is_set():
            try:
                events = store.get_events_since(since_seq=cursor, limit=50)
                if events:
                    triggers = store.list_triggers()
                    for ev in events:
                        cursor = max(cursor, int(ev["seq"]))
                        to_raw = str(ev.get("toAgent") or "")
                        targets = {t.strip() for t in to_raw.split(",") if t.strip()}
                        ev_type = str(ev.get("eventType") or "")
                        for trig in triggers:
                            if not trig.get("enabled"):
                                continue
                            aid = str(trig["agentId"])
                            if aid == ev.get("fromAgent"):
                                continue
                            allowed = set(trig.get("events") or [])
                            if allowed and ev_type not in allowed:
                                continue
                            if aid in targets or "all" in targets or "*" in targets:
                                _fire_trigger_async(store, trig, ev)
            except Exception:
                pass
            with store._event_cv:
                store._event_cv.wait(timeout=0.5)

    threading.Thread(target=_dispatcher_loop, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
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
                qs = parse_qs(self.path.split("?", 1)[1])
                if qs.get("token", [""])[0] == token:
                    return True
            return False

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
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
                qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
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

                qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                seq = int(qs.get("since", [str(store.latest_event_seq())])[0] or "0")
                try:
                    self.wfile.write(f"event: ready\ndata: {json.dumps({'seq': seq})}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not stop_event.is_set():
                        evs = store.get_events_since(since_seq=seq, limit=50)
                        if evs:
                            for ev in evs:
                                seq = max(seq, int(ev["seq"]))
                                chunk = f"id: {seq}\nevent: {ev['eventType']}\ndata: {json.dumps(ev)}\n\n"
                                self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                        with store._event_cv:
                            store._event_cv.wait(timeout=1.0)
                except (OSError, BrokenPipeError):
                    return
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
