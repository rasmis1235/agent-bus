"""Loopback HTTP daemon hosting Live Web Dashboard, REST tool endpoints, and Streamable HTTP /mcp."""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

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


def create_http_server(
    repo_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT_START,
    auth_token: str | None = None,
    require_auth: bool = True,
) -> tuple[ThreadingHTTPServer, str, AgentBusStore, Path]:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Refusing non-loopback bind host '{host}'; AgentBus enforces loopback-only binding.")

    store = AgentBusStore(repo_dir)
    router = HybridStoreRouter(repo_dir, direct_store=store)
    mcp_app = AgentBusMcpApp(router)
    token = (auth_token if auth_token is not None else secrets.token_hex(24)) if require_auth else ""
    dashboard_html = render_dashboard_html(token).encode("utf-8")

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

        def _authorized(self) -> bool:
            if not token:
                return True
            return self.headers.get("Authorization") == f"Bearer {token}"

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

    # Bind requested port (or port=0 for OS ephemeral port, or scan fallback range if 47320 busy)
    srv: ThreadingHTTPServer | None = None
    if port == 0:
        srv = ThreadingHTTPServer((host, 0), Handler)
    else:
        for candidate_port in range(port, DEFAULT_PORT_END + 1):
            try:
                srv = ThreadingHTTPServer((host, candidate_port), Handler)
                break
            except OSError:
                continue
    if srv is None:
        store.close()
        raise RuntimeError(f"Could not bind AgentBus daemon on {host}:{port}..{DEFAULT_PORT_END}")

    actual_port = srv.server_address[1]
    manifest_path = write_daemon_manifest(repo_dir, host=host, port=actual_port, token=token)
    return srv, token, store, manifest_path
