"""Comprehensive unit and end-to-end tests for AgentBus mediator, MCP server, HTTP dashboard, and CLI."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_DIR))

from agent_bus.cli import main as cli_main
from agent_bus.mcp_app import AgentBusMcpApp, HybridStoreRouter
from agent_bus.notify import discover_codex_thread, evaluate_hook, update_runtime
from agent_bus.server import create_http_server
from agent_bus.service import install_autostart_service, service_status, uninstall_autostart_service
from agent_bus.setup_wizard import build_universal_connect_info, run_auto_setup
from agent_bus.store import AgentBusStore, paths_overlap


class TestAgentBus(unittest.TestCase):
    def test_path_overlap_rules(self) -> None:
        self.assertTrue(paths_overlap("src/auth/**", "src/auth/login.py"))
        self.assertTrue(paths_overlap("src/auth", "src/auth/tokens.py"))
        self.assertTrue(paths_overlap("*.py", "app.py"))
        self.assertFalse(paths_overlap("src/auth/**", "src/ui/button.tsx"))
        self.assertFalse(paths_overlap("docs/README.md", "tests/test_auth.py"))

    def test_cross_agent_tasks_locks_inbox_memory_and_mirrors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            store = AgentBusStore(repo)
            try:
                store.register_agent(
                    agent_id="claude-arch",
                    client="claude",
                    account_label="work",
                    branch="feat/auth",
                    capabilities=["architecture", "backend"],
                )
                store.register_agent(
                    agent_id="chatgpt-qa",
                    client="chatgpt",
                    account_label="plus",
                    branch="feat/auth",
                    capabilities=["testing"],
                )

                # Create & atomically claim task
                t = store.create_task(
                    title="Implement JWT refresh",
                    created_by="antigravity-lead",
                    assigned_to="claude-arch",
                    priority="high",
                    paths=["src/auth/**"],
                )
                claimed = store.claim_task(task_id=t["taskId"], agent_id="claude-arch")
                self.assertEqual(claimed["status"], "in_progress")

                # Concurrent claim by another agent must fail atomically
                with self.assertRaises(RuntimeError):
                    store.claim_task(task_id=t["taskId"], agent_id="chatgpt-qa")

                # Exclusive path lock & collision guard
                lock1 = store.claim_paths(agent_id="claude-arch", paths=["src/auth/**"], reason="JWT work")
                self.assertTrue(lock1["granted"])
                lock_conflict = store.claim_paths(agent_id="chatgpt-qa", paths=["src/auth/refresh.py"])
                self.assertFalse(lock_conflict["granted"])
                self.assertEqual(lock_conflict["conflicts"][0]["heldBy"], "claude-arch")

                # Non-overlapping path succeeds
                lock_ok = store.claim_paths(agent_id="chatgpt-qa", paths=["tests/auth/**"], reason="Add tests")
                self.assertTrue(lock_ok["granted"])

                # Delegate task & confirm automatic inbox handoff message
                store.delegate_task(
                    task_id=t["taskId"],
                    from_agent="claude-arch",
                    to_agent="chatgpt-qa",
                    handoff_note="JWT code ready; please add edge-case tests",
                )
                inbox = store.read_inbox(agent_id="chatgpt-qa", unread_only=True)
                self.assertTrue(any(m["taskId"] == t["taskId"] for m in inbox))

                # Acknowledge inbox
                store.ack_messages(agent_id="chatgpt-qa", message_ids=[m["messageId"] for m in inbox])
                self.assertEqual(store.read_inbox(agent_id="chatgpt-qa", unread_only=True), [])

                # Memory + briefing + complete
                store.set_memory(key="auth.algo", value="Use EdDSA tokens", author="claude-arch")
                brief = store.repo_briefing(agent_id="antigravity-lead")
                self.assertEqual(len(brief["agents"]), 2)
                self.assertTrue(any(x["key"] == "auth.algo" for x in brief["sharedMemory"]))

                done = store.update_task(
                    task_id=t["taskId"],
                    agent_id="chatgpt-qa",
                    status="done",
                    summary="Added 12 JWT tests",
                    files_changed=["tests/auth/test_jwt.py"],
                    release_claims=True,
                )
                self.assertEqual(done["status"], "done")
                self.assertTrue((repo / ".agentbus" / "MEMORY.md").is_file())
                self.assertTrue((repo / ".agentbus" / "AGENTBUS_CHANGELOG.md").is_file())
                self.assertTrue((repo / ".agentbus" / "WORKSPACE_MAP.md").is_file())
            finally:
                store.close()

    def test_http_dashboard_auth_mcp_and_daemon_autoproxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            # Refuses non-loopback bind
            with self.assertRaises(ValueError):
                create_http_server(repo, host="0.0.0.0", port=0)

            srv, token, store, manifest = create_http_server(repo, host="127.0.0.1", port=0, auth_token="bus-secret")
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # Dashboard loads cleanly
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("AgentBus", html)
                    self.assertIn("Live Task Board", html)

                # Rejects unauthenticated /mcp
                unauth = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(unauth, timeout=3)
                self.assertEqual(ctx.exception.code, 401)

                # Valid Streamable HTTP MCP calls
                def rpc(payload: dict[str, Any]) -> dict[str, Any]:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/mcp",
                        data=json.dumps(payload).encode("utf-8"),
                        method="POST",
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {token}",
                        },
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                self.assertEqual(init["result"]["serverInfo"]["name"], "agent-bus")

                tools_list = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                tool_names = {item["name"] for item in tools_list["result"]["tools"]}
                self.assertIn("repo_briefing", tool_names)
                self.assertIn("paths_claim", tool_names)
                self.assertIn("task_delegate", tool_names)

                # HybridStoreRouter auto-discovers live daemon & calls over REST
                stdio_router = HybridStoreRouter(repo)
                mcp_stdio_app = AgentBusMcpApp(stdio_router)
                reg = mcp_stdio_app.call_tool(
                    "agent_register",
                    {"agentId": "antigravity-1", "client": "antigravity", "workingOn": "MCP integration"},
                )
                self.assertEqual(reg["agentId"], "antigravity-1")
                snap = json.loads(
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/snapshot",
                            headers={"Authorization": f"Bearer {token}"},
                        ),
                        timeout=3,
                    )
                    .read()
                    .decode("utf-8")
                )
                self.assertTrue(any(a["agentId"] == "antigravity-1" for a in snap["agents"]))
            finally:
                srv.shutdown()
                srv.server_close()
                store.close()
                if manifest.exists():
                    manifest.unlink()

            # Fallback works cleanly offline directly against SQLite WAL after daemon stops
            offline_router = HybridStoreRouter(repo)
            try:
                brief = offline_router.dispatch("repo_briefing", {"agentId": "antigravity-1"})
                self.assertTrue(any(a["agentId"] == "antigravity-1" for a in brief["agents"]))
            finally:
                if offline_router._store is not None:
                    offline_router._store.close()

    def test_cli_init_workflow_and_relay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual(cli_main(["init", "--repo", str(repo)]), 0)
            self.assertTrue((repo / "AGENTS.md").is_file())
            self.assertTrue((repo / ".agentbus" / "client-configs.json").is_file())

            self.assertEqual(
                cli_main(["task", "create", "--repo", str(repo), "--agent", "human", "--title", "Write CLI docs", "--to", "cursor-1"]),
                0,
            )
            self.assertEqual(
                cli_main(["msg", "send", "--repo", str(repo), "--agent", "human", "--to", "all", "--body", "Please run tests"]),
                0,
            )

            # Test CLI relay invoking Python script that verifies injected AgentBus briefing context
            py_cmd = f'"{sys.executable}" -c "import sys; data=sys.stdin.read(); assert \'AgentBus Live Context\' in data; print(\'RELAY_OK\')"'
            rc = cli_main(
                [
                    "relay",
                    "--repo",
                    str(repo),
                    "--agent",
                    "codex-work",
                    "--client",
                    "codex",
                    "--account",
                    "work",
                    "--cmd",
                    py_cmd,
                    "--prompt",
                    "Run docs pass",
                ]
            )
            self.assertEqual(rc, 0)

            s = AgentBusStore(repo)
            try:
                logs = s.recent_changelog(agent_id="codex-work")
                self.assertTrue(any(ev["action"] == "relay.complete" for ev in logs))
            finally:
                s.close()

    def test_checkpoint_limit_handoff_lock_transfer_and_exact_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            store = AgentBusStore(repo)
            try:
                store.register_agent(agent_id="claude-work", client="claude", account_label="work")
                store.register_agent(agent_id="chatgpt-backup", client="chatgpt", account_label="plus")

                task = store.create_task(
                    title="Implement Stripe webhook verification",
                    created_by="human",
                    assigned_to="claude-work",
                    priority="urgent",
                    paths=["src/pay/**"],
                )
                store.claim_task(task_id=task["taskId"], agent_id="claude-work")
                lock = store.claim_paths(agent_id="claude-work", paths=["src/pay/**"], reason="Stripe edits")
                self.assertTrue(lock["granted"])

                cp = store.save_checkpoint(
                    task_id=task["taskId"],
                    agent_id="claude-work",
                    progress_pct=55,
                    completed_steps=["Parsed Stripe-Signature header", "Added timestamp tolerance"],
                    remaining_steps=["Compute HMAC-SHA256 digest", "Add unit tests"],
                    current_file="src/pay/webhook.py",
                    current_location="line 48: verify_signature",
                    files_modified=["src/pay/webhook.py"],
                    next_action="Compute HMAC-SHA256 digest and compare securely",
                    verification_state="2 existing pay tests pass",
                    working_branch="feat/stripe-webhook",
                )
                self.assertEqual(cp["progressPct"], 55)

                # Agent A hits rate limit mid-work -> transfers locks and ships exact state
                ho = store.handoff_on_limit(
                    task_id=task["taskId"],
                    from_agent="claude-work",
                    to_agent="chatgpt-backup",
                    limit_reason="rate_limit",
                    progress_pct=55,
                    completed_steps=cp["completedSteps"],
                    remaining_steps=cp["remainingSteps"],
                    current_file="src/pay/webhook.py",
                    current_location="line 48: verify_signature",
                    files_modified=["src/pay/webhook.py"],
                    next_action="Compute HMAC-SHA256 digest and compare securely",
                )
                self.assertEqual(ho["task"]["status"], "handoff_ready")
                self.assertIn("src/pay/**", ho["transferredPaths"])

                agents = {a["agentId"]: a for a in store.list_agents()}
                self.assertEqual(agents["claude-work"]["status"], "rate_limited")

                inbox = store.read_inbox(agent_id="chatgpt-backup", unread_only=True)
                self.assertTrue(any("LIMIT HANDOFF (55%)" in m["subject"] for m in inbox))

                # Agent B resumes exactly where Agent A stopped
                resumed = store.resume_task(task_id=task["taskId"], agent_id="chatgpt-backup")
                self.assertEqual(resumed["task"]["status"], "in_progress")
                self.assertEqual(resumed["task"]["claimedBy"], "chatgpt-backup")
                self.assertIn("Compute HMAC-SHA256 digest", resumed["resumePrompt"])
                self.assertIn("src/pay/webhook.py", resumed["resumePrompt"])
                self.assertTrue((repo / ".agentbus" / "AGENTBUS_CHECKPOINTS.md").is_file())
            finally:
                store.close()

    def test_setup_wizard_auto_configures_isolated_home_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample-repo"
            repo.mkdir()
            fake_home = root / "home"
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".cursor").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".claude.json").write_text('{"mcpServers": {"existing": {"command": "x"}}}', encoding="utf-8")
            (fake_home / ".codex" / "config.toml").write_text(
                'model = "gpt-5"\n\n[mcp_servers.other.env]\nKEY = "val"\n',
                encoding="utf-8",
            )

            res = run_auto_setup(repo, home_dir=fake_home, start_daemon=False)
            self.assertEqual(res["status"], "DONE SETUP")
            self.assertTrue((repo / "AGENTS.md").is_file())
            self.assertTrue((repo / "CLAUDE.md").is_file())
            self.assertTrue((repo / ".cursor" / "rules" / "agent-bus.mdc").is_file())
            self.assertTrue((repo / ".mcp.json").is_file())

            claude_cfg = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
            self.assertIn("existing", claude_cfg["mcpServers"])
            self.assertIn("agent-bus", claude_cfg["mcpServers"])
            self.assertTrue((fake_home / ".claude.json.bak").is_file())

            agy_cfg = json.loads((fake_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("agent-bus", agy_cfg["mcpServers"])
            codex_toml = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.agent-bus]", codex_toml)

            # Re-running setup twice must not corrupt TOML when args = [...] contains '['
            res2 = run_auto_setup(repo, home_dir=fake_home, start_daemon=False)
            self.assertEqual(res2["status"], "DONE SETUP")
            codex_toml_2 = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertEqual(codex_toml_2.count("[mcp_servers.agent-bus]"), 1)
            self.assertEqual(codex_toml_2.count('args = ["'), 1)
            if sys.version_info >= (3, 11):
                import tomllib
                parsed_toml = tomllib.loads(codex_toml_2)
                self.assertEqual(parsed_toml["mcp_servers"]["other"]["env"], {"KEY": "val"})
                self.assertIn("agent-bus", parsed_toml["mcp_servers"])
                self.assertEqual(parsed_toml["mcp_servers"]["agent-bus"]["args"][-1], str(repo.resolve()))

    def test_relay_auto_failover_on_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            primary_cmd = f'"{sys.executable}" -c "import sys; print(\'Error: 429 rate limit exceeded\'); sys.exit(2)"'
            fallback_cmd = f'"{sys.executable}" -c "import sys; data=sys.stdin.read(); assert \'RESUMING TASK\' in data; print(\'FALLBACK_DONE\')"'
            rc = cli_main(
                [
                    "relay",
                    "--repo",
                    str(repo),
                    "--agent",
                    "claude-primary",
                    "--cmd",
                    primary_cmd,
                    "--fallback-agent",
                    "codex-backup",
                    "--fallback-cmd",
                    fallback_cmd,
                    "--prompt",
                    "Finish API handlers",
                ]
            )
            self.assertEqual(rc, 0)
            s = AgentBusStore(repo)
            try:
                logs = s.recent_changelog(agent_id="codex-backup")
                self.assertTrue(any(ev["action"] == "relay.failover_complete" for ev in logs))
            finally:
                s.close()

    def test_wait_wakes_on_task_completion_or_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            store = AgentBusStore(repo)
            try:
                t = store.create_task(title="Async research", created_by="antigravity-lead", assigned_to="chatgpt")
            finally:
                store.close()

            def worker_finish() -> None:
                time.sleep(0.25)
                ws = AgentBusStore(repo)
                try:
                    ws.update_task(task_id=t["taskId"], agent_id="chatgpt", status="done", summary="Research complete")
                finally:
                    ws.close()

            th = threading.Thread(target=worker_finish, daemon=True)
            th.start()
            rc = cli_main([
                "wait",
                "--repo", str(repo),
                "--agent", "antigravity-lead",
                "--task-id", t["taskId"],
                "--interval", "0.1",
                "--timeout", "5.0",
            ])
            th.join(timeout=2)
            self.assertEqual(rc, 0)

    def test_auto_ping_on_task_finish_watchers_and_await(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            store = AgentBusStore(repo)
            try:
                t = store.create_task(
                    title="Build auth guard",
                    created_by="antigravity-lead",
                    assigned_to="chatgpt",
                    watchers=["claude-reviewer"],
                )
                store.watch_task(task_id=t["taskId"], agent_id="cursor-observer")
                store.claim_task(task_id=t["taskId"], agent_id="chatgpt")

                done = store.update_task(
                    task_id=t["taskId"],
                    agent_id="chatgpt",
                    status="done",
                    summary="Auth guard complete and tested",
                )
                self.assertEqual(
                    done["autoPingedAgents"],
                    ["antigravity-lead", "claude-reviewer", "cursor-observer"],
                )

                for watcher in ("antigravity-lead", "claude-reviewer", "cursor-observer"):
                    inbox = store.read_inbox(agent_id=watcher, unread_only=True)
                    self.assertTrue(
                        any("[AUTO-PING]" in m["subject"] and m["taskId"] == t["taskId"] for m in inbox),
                        f"Missing auto-ping for {watcher}",
                    )

                # Test live blocking await_events from another thread
                t2 = store.create_task(title="Second task", created_by="antigravity-lead", assigned_to="chatgpt")

                def finish_second() -> None:
                    time.sleep(0.2)
                    s2 = AgentBusStore(repo)
                    try:
                        s2.update_task(task_id=t2["taskId"], agent_id="chatgpt", status="done", summary="Second done")
                    finally:
                        s2.close()

                th = threading.Thread(target=finish_second, daemon=True)
                th.start()
                woken = store.await_events(agent_id="antigravity-lead", task_id=t2["taskId"], timeout_seconds=5.0)
                th.join(timeout=2)
                self.assertTrue(woken["woken"])
                self.assertEqual(woken["task"]["status"], "done")
            finally:
                store.close()

    def test_http_sse_events_and_auto_wake_webhook_and_cli_trigger(self) -> None:
        received_hooks: list[dict[str, Any]] = []
        hook_ev = threading.Event()

        class HookHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                received_hooks.append(payload)
                hook_ev.set()
                self.send_response(HTTPStatus.OK)
                self.end_headers()

        hook_srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                srv, token, store, manifest = create_http_server(repo, host="127.0.0.1", port=0, auth_token="sse-tok")
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                cli_marker = repo / "cli_wake_output.txt"
                try:
                    store.register_trigger(
                        agent_id="antigravity-lead",
                        webhook_url=f"http://127.0.0.1:{hook_port}/hook",
                    )
                    cli_cmd = (
                        f'"{sys.executable}" -c "import sys, pathlib; '
                        f'pathlib.Path(r\'{cli_marker}\').write_text(sys.stdin.read(), encoding=\'utf-8\')"'
                    )
                    store.register_trigger(agent_id="fclaude-watcher", cli_cmd=cli_cmd)

                    t = store.create_task(
                        title="Generate assets",
                        created_by="antigravity-lead",
                        assigned_to="chatgpt",
                        watchers=["fclaude-watcher"],
                    )
                    store.update_task(
                        task_id=t["taskId"],
                        agent_id="chatgpt",
                        status="done",
                        summary="Assets generated",
                    )

                    self.assertTrue(hook_ev.wait(timeout=5.0), "Webhook trigger did not fire")
                    self.assertEqual(received_hooks[0]["event"]["eventType"], "task.done")
                    self.assertEqual(received_hooks[0]["event"]["taskId"], t["taskId"])

                    # Poll briefly for CLI trigger file write
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not cli_marker.is_file():
                        time.sleep(0.1)
                    self.assertTrue(cli_marker.is_file(), "CLI auto-wake trigger did not run")
                    self.assertIn("AgentBus AUTO-PING for fclaude-watcher", cli_marker.read_text(encoding="utf-8"))

                    # Verify /api/events/poll endpoint
                    poll_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/events/poll?since=0",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    with urllib.request.urlopen(poll_req, timeout=3) as resp:
                        polled = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(any(ev["eventType"] == "task.done" for ev in polled["events"]))
                finally:
                    srv.shutdown()
                    srv.server_close()
                    store.close()
                    if manifest.exists():
                        manifest.unlink()
        finally:
            hook_srv.shutdown()
            hook_srv.server_close()

    def test_incoming_message_retries_visible_ping_and_delivery_ack(self) -> None:
        attempts: list[int] = []
        delivered_payloads: list[dict[str, Any]] = []
        delivered_ev = threading.Event()

        class FlakyWebhookHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                attempts.append(len(attempts) + 1)
                if len(attempts) < 3:
                    self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
                    self.end_headers()
                    return
                delivered_payloads.append(payload)
                delivered_ev.set()
                self.send_response(HTTPStatus.OK)
                self.end_headers()

        wh_srv = ThreadingHTTPServer(("127.0.0.1", 0), FlakyWebhookHandler)
        wh_port = wh_srv.server_address[1]
        threading.Thread(target=wh_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                srv, token, store, manifest = create_http_server(
                    repo,
                    host="127.0.0.1",
                    port=0,
                    auth_token="retry-tok",
                    retry_delay_seconds=0.1,
                )
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()

                sse_events: list[str] = []
                sse_ping_ev = threading.Event()

                def _read_sse() -> None:
                    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/events?since=0&token={token}")
                    try:
                        with urllib.request.urlopen(req, timeout=8) as resp:
                            for raw in resp:
                                line = raw.decode("utf-8", errors="replace").strip()
                                if line.startswith("event:"):
                                    ev_name = line.split(":", 1)[1].strip()
                                    sse_events.append(ev_name)
                                    if ev_name == "ping.visible":
                                        sse_ping_ev.set()
                                        return
                    except Exception:
                        return

                sse_thread = threading.Thread(target=_read_sse, daemon=True)
                sse_thread.start()
                time.sleep(0.1)

                try:
                    store.register_agent(agent_id="antigravity-lead", client="antigravity")
                    store.register_agent(agent_id="codex-nexarith", client="codex")
                    store.register_trigger(
                        agent_id="codex-nexarith",
                        webhook_url=f"http://127.0.0.1:{wh_port}/wake",
                    )

                    sent = store.send_message(
                        from_agent="antigravity-lead",
                        to_agent="codex-nexarith",
                        subject="Ping after validation",
                        body="Please verify Nexarith checkpoint integrity.",
                        priority="high",
                    )

                    self.assertTrue(delivered_ev.wait(timeout=6.0), "Delivery did not succeed after retries")
                    self.assertTrue(sse_ping_ev.wait(timeout=4.0), f"SSE visible ping missing; saw {sse_events}")
                    self.assertEqual(len(attempts), 3)
                    self.assertEqual(delivered_payloads[0]["messageId"], sent["messageId"])
                    self.assertIn("ping.visible", sse_events)

                    # Verify delivery record reflects 3 attempts and delivered status
                    delivs = store.list_deliveries(message_id=sent["messageId"])
                    self.assertEqual(len(delivs), 1)
                    self.assertEqual(delivs[0]["status"], "delivered")
                    self.assertEqual(delivs[0]["attemptCount"], 3)

                    # Delivery acknowledgment transitions status to acked
                    acked = store.ack_delivery(agent_id="codex-nexarith", delivery_id=delivs[0]["deliveryId"])
                    self.assertEqual(acked["status"], "acked")
                    after = store.list_deliveries(message_id=sent["messageId"])
                    self.assertEqual(after[0]["status"], "acked")
                    self.assertTrue(bool(after[0]["ackedAt"]))
                finally:
                    srv.shutdown()
                    srv.server_close()
                    store.close()
                    if manifest.exists():
                        manifest.unlink()
        finally:
            wh_srv.shutdown()
            wh_srv.server_close()

    def test_hooks_inject_pings_without_manual_inbox_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            store = AgentBusStore(repo)
            try:
                store.register_agent(agent_id="antigravity-lead", client="antigravity")
                store.register_agent(agent_id="codex-nexarith", client="codex")
                store.register_agent(agent_id="claude-reviewer", client="claude")

                m1 = store.send_message(
                    from_agent="codex-nexarith",
                    to_agent="antigravity-lead",
                    subject="Training epoch finished",
                    body="Metrics look clean; ready for evaluation.",
                    priority="high",
                )
                m2 = store.send_message(
                    from_agent="antigravity-lead",
                    to_agent="codex-nexarith",
                    subject="Run eval suite",
                    body="Please run pytest -q without interrupting training.",
                )
                m3 = store.send_message(
                    from_agent="antigravity-lead",
                    to_agent="claude-reviewer",
                    subject="Review diff",
                    body="Check auth middleware changes.",
                )
            finally:
                store.close()

            agy_pre = evaluate_hook(
                repo,
                client="antigravity",
                event="PreInvocation",
                raw_stdin=json.dumps({"conversationId": "conv-1", "invocationNum": 0}),
            )
            self.assertIn("injectSteps", agy_pre)
            self.assertIn("Training epoch finished", agy_pre["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Stop hook blocks exit while unacked pings have not yet triggered a Stop continuation
            agy_stop = evaluate_hook(
                repo,
                client="antigravity",
                event="Stop",
                raw_stdin=json.dumps({"conversationId": "conv-1", "continuationActive": False}),
            )
            self.assertEqual(agy_stop.get("decision"), "continue")
            self.assertIn(m1["messageId"], agy_stop.get("reason", ""))

            codex_prompt = evaluate_hook(
                repo,
                client="codex",
                event="UserPromptSubmit",
                raw_stdin=json.dumps({"thread_id": "thr-1"}),
            )
            self.assertEqual(codex_prompt["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn(m2["messageId"], codex_prompt["hookSpecificOutput"]["additionalContext"])

            claude_stop = evaluate_hook(
                repo,
                client="claude",
                event="Stop",
                raw_stdin=json.dumps({"session_id": "cl-1"}),
            )
            self.assertEqual(claude_stop.get("decision"), "block")
            self.assertIn(m3["messageId"], claude_stop.get("reason", ""))

            # Once acked, hooks become silent no-ops
            store = AgentBusStore(repo)
            try:
                store.ack_messages(agent_id="antigravity-lead", message_ids=[m1["messageId"]])
            finally:
                store.close()
            agy_after = evaluate_hook(
                repo,
                client="antigravity",
                event="PreInvocation",
                raw_stdin=json.dumps({"conversationId": "conv-2"}),
            )
            self.assertEqual(agy_after, {})

    def test_mcp_resource_subscription_and_stdio_push_notification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_store = AgentBusStore(repo)
            init_store.close()
            env = {
                **dict(__import__("os").environ),
                "PYTHONPATH": str(SRC_DIR),
                "PYTHONUNBUFFERED": "1",
                "AGENTBUS_AUTO_START": "0",
            }
            proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "agent_bus", "mcp", "--repo", str(repo)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
                proc.stdin.flush()
                init_resp = json.loads(proc.stdout.readline())
                self.assertTrue(init_resp["result"]["capabilities"]["resources"]["subscribe"])

                proc.stdin.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "resources/subscribe",
                            "params": {"uri": "agentbus://inbox/all"},
                        }
                    )
                    + "\n"
                )
                proc.stdin.flush()
                sub_resp = json.loads(proc.stdout.readline())
                self.assertEqual(sub_resp["result"], {})

                # Inject an incoming message via another store handle
                store = AgentBusStore(repo)
                try:
                    store.send_message(
                        from_agent="codex-nexarith",
                        to_agent="antigravity-lead",
                        subject="MCP push verify",
                        body="Confirm resource notification pushes over stdio.",
                    )
                finally:
                    store.close()

                # Read async push notifications with a non-hanging reader thread
                seen_methods: list[str] = []
                got_push = threading.Event()

                def _read_push() -> None:
                    assert proc.stdout is not None
                    while True:
                        line = proc.stdout.readline()
                        if not line:
                            break
                        msg = json.loads(line)
                        if "method" in msg:
                            seen_methods.append(msg["method"])
                            if "notifications/resources/updated" in seen_methods:
                                got_push.set()
                                return

                rt = threading.Thread(target=_read_push, daemon=True)
                rt.start()
                self.assertTrue(got_push.wait(timeout=6.0), f"Did not receive MCP push notification; got {seen_methods}")
                self.assertIn("notifications/resources/updated", seen_methods)
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_setup_installs_hooks_and_codex_thread_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "my-proj"
            repo.mkdir()
            fake_home = root / "home"
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".claude" / "settings.json").write_text(
                json.dumps({"model": "sonnet", "hooks": {"Notification": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}),
                encoding="utf-8",
            )
            # Create an isolated synthetic Codex state_5.sqlite matching repo
            c_db = sqlite3.connect(str(fake_home / ".codex" / "state_5.sqlite"))
            c_db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, title TEXT, updated_at INTEGER)")
            c_db.execute("INSERT INTO threads VALUES ('thr-nex-123', ?, 'Working on my-proj', 100)", (str(repo.resolve()),))
            c_db.commit()
            c_db.close()

            discovered = discover_codex_thread(repo, codex_home=fake_home / ".codex")
            self.assertEqual(discovered, "thr-nex-123")

            res = run_auto_setup(repo, home_dir=fake_home, start_daemon=False)
            self.assertEqual(res["codexThreadBound"], "thr-nex-123")
            self.assertTrue((repo / ".agents" / "hooks.json").is_file())
            self.assertTrue((repo / ".codex" / "hooks.json").is_file())
            self.assertTrue((repo / ".claude" / "settings.json").is_file())

            # Existing Claude setting keys + hooks preserved alongside AgentBus hooks
            cl_global = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(cl_global["model"], "sonnet")
            self.assertIn("Notification", cl_global["hooks"])
            self.assertIn("Stop", cl_global["hooks"])

            # Runtime view never exposes secret CSRF tokens
            update_runtime(repo, "antigravity", {"lsAddress": "127.0.0.1:9999", "csrfToken": "secret-csrf-xyz"})
            from agent_bus.notify import sanitized_runtime_view
            safe_rt = sanitized_runtime_view(repo)
            self.assertNotIn("csrfToken", safe_rt["antigravity"])
            self.assertTrue(safe_rt["antigravity"]["hasCsrfToken"])

    def test_antigravity_idle_wake_and_workspace_isolation(self) -> None:
        rpc_calls: list[tuple[str, dict[str, Any]]] = []
        created_ev = threading.Event()
        conv_state = {"runState": "RUN_STATE_IDLE"}

        class MockAgyHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                method = self.path.rsplit("/", 1)[-1]
                rpc_calls.append((method, body))
                if method == "ListConversations":
                    resp = {"conversations": [{"id": "conv-idle", "state": {"runState": conv_state["runState"]}}]}
                elif method == "CreateConversation":
                    resp = {"conversation": {"id": "conv-woken-1"}}
                    created_ev.set()
                else:
                    resp = {}
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        ls_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAgyHandler)
        ls_port = ls_srv.server_address[1]
        threading.Thread(target=ls_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "target-repo"
                other_repo = Path(tmp) / "other-repo"
                repo.mkdir()
                other_repo.mkdir()

                store = AgentBusStore(repo)
                store.register_agent(agent_id="antigravity-main", client="antigravity")
                m0 = store.send_message(from_agent="codex", to_agent="antigravity-main", body="Check Nexarith metrics")
                store.close()

                # Hook invoked from an unrelated workspace must ignore and preserve target-repo runtime
                other_res = evaluate_hook(
                    repo,
                    client="antigravity",
                    event="PreInvocation",
                    raw_stdin=json.dumps({"conversationId": "conv-other", "workspacePaths": [str(other_repo)]}),
                )
                self.assertEqual(other_res, {})

                # Hook invoked from matching workspace injects the message cleanly
                same_res = evaluate_hook(
                    repo,
                    client="antigravity",
                    event="PreInvocation",
                    raw_stdin=json.dumps({"conversationId": "conv-main", "workspacePaths": [str(repo)]}),
                )
                self.assertIn("injectSteps", same_res)
                self.assertIn(m0["messageId"], same_res["injectSteps"][0]["systemMessage"]["systemMessage"])

                # Bind mock Antigravity ConversationService and test idle out-of-band wake
                update_runtime(
                    repo,
                    "antigravity",
                    {
                        "lsAddress": f"127.0.0.1:{ls_port}",
                        "csrfToken": "tok-123",
                        "projectId": "proj-nex",
                        "conversationId": "conv-idle",
                        "autoWake": True,
                    },
                )
                srv, _tok, dstore, manifest = create_http_server(repo, host="127.0.0.1", port=0, auth_token="t")
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    m1 = dstore.send_message(
                        from_agent="codex-nexarith",
                        to_agent="antigravity-main",
                        subject="Reconcile throughput",
                        body="Please reconcile tok/s denominator.",
                    )
                    self.assertTrue(created_ev.wait(timeout=5.0), f"CreateConversation not invoked; rpc_calls={rpc_calls}")
                    methods = [m for m, _ in rpc_calls]
                    self.assertIn("ListConversations", methods)
                    self.assertIn("CreateConversation", methods)
                    create_body = next(b for m, b in rpc_calls if m == "CreateConversation")
                    self.assertEqual(create_body["projectId"], "proj-nex")
                    self.assertIn(m1["messageId"], create_body["prompt"][0]["text"])

                    deadline = time.monotonic() + 3.0
                    delivs: list[dict[str, Any]] = []
                    while time.monotonic() < deadline:
                        delivs = dstore.list_deliveries(message_id=m1["messageId"])
                        if delivs and delivs[0]["status"] == "delivered":
                            break
                        time.sleep(0.05)
                    self.assertEqual(delivs[0]["status"], "delivered")
                    self.assertEqual(delivs[0]["channel"], "antigravity_conversation")
                finally:
                    srv.shutdown()
                    srv.server_close()
                    dstore.close()
                    if manifest.exists():
                        manifest.unlink()
        finally:
            ls_srv.shutdown()
            ls_srv.server_close()

    def test_universal_onboarding_mcp_instructions_guide_and_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "universal-repo"
            fake_home = root / "home"
            (repo / ".vscode").mkdir(parents=True)
            (fake_home / ".codeium" / "windsurf").mkdir(parents=True)
            (fake_home / ".config" / "opencode").mkdir(parents=True)
            (fake_home / ".gemini").mkdir(parents=True)

            # Auto setup wires Windsurf, VS Code, OpenCode, Gemini + autostart service cleanly
            res = run_auto_setup(repo, home_dir=fake_home, start_daemon=False, install_service=True)
            self.assertTrue(res["autostartService"]["autostart"])
            self.assertTrue((fake_home / ".codeium" / "windsurf" / "mcp_config.json").is_file())
            self.assertTrue((repo / ".vscode" / "mcp.json").is_file())
            self.assertTrue((fake_home / ".config" / "opencode" / "opencode.json").is_file())

            svc_st = service_status(repo, home_dir=fake_home)
            self.assertTrue(svc_st["autostartInstalled"])
            un_res = uninstall_autostart_service(repo, home_dir=fake_home, stop_now=False)
            self.assertTrue(un_res["removed"])
            self.assertFalse(service_status(repo, home_dir=fake_home)["autostartInstalled"])

            srv, tok, store, manifest = create_http_server(repo, host="127.0.0.1", port=0, auth_token="uni-secret-tok")
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                # 1. Unauthenticated /.well-known/agent-bus.json and /guide never leak bearer token
                wk_raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/.well-known/agent-bus.json", timeout=3).read().decode()
                self.assertNotIn("uni-secret-tok", wk_raw)
                wk = json.loads(wk_raw)
                self.assertEqual(wk["quickstart"]["tool"], "agent_onboard")

                guide_raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/guide", timeout=3).read().decode()
                self.assertIn("agent_onboard", guide_raw)
                self.assertIn("/mcp", guide_raw)
                self.assertNotIn("uni-secret-tok", guide_raw)

                # 2. MCP initialize returns instructions & prompts capability, agent_onboard works with zero args
                mcp_app = AgentBusMcpApp(HybridStoreRouter(repo, direct_store=store))
                init_res = mcp_app.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                assert init_res is not None
                self.assertIn("agent_onboard", init_res["result"]["instructions"])
                self.assertIn("prompts", init_res["result"]["capabilities"])

                prompts = mcp_app.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "prompts/list", "params": {}})
                assert prompts is not None
                self.assertTrue(any(p["name"] == "agentbus_quickstart" for p in prompts["result"]["prompts"]))

                got_p = mcp_app.handle_jsonrpc(
                    {"jsonrpc": "2.0", "id": 3, "method": "prompts/get", "params": {"name": "agentbus_quickstart", "arguments": {"client": "windsurf"}}}
                )
                assert got_p is not None
                self.assertIn("agent_onboard", got_p["result"]["messages"][0]["content"]["text"])

                onboarded = mcp_app.call_tool("agent_onboard", {"client": "windsurf", "workingOn": "Add telemetry"})
                self.assertTrue(onboarded["ok"])
                self.assertTrue(onboarded["agentId"].startswith("windsurf-"))
                self.assertIn("agent_register", onboarded["availableTools"])

                # 3. Verify Streamable HTTP GET /mcp SSE opens cleanly with bearer auth
                mcp_sse_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp?token={tok}",
                )
                with urllib.request.urlopen(mcp_sse_req, timeout=3) as sresp:
                    first_line = sresp.readline().decode()
                    second_line = sresp.readline().decode()
                    self.assertIn("event: message", first_line)
                    self.assertIn("notifications/message", second_line)

                info = build_universal_connect_info(repo, port=port)
                self.assertIn("agent_onboard", info["universalPrompt"])
            finally:
                srv.shutdown()
                srv.server_close()
                store.close()
                if manifest.exists():
                    manifest.unlink()

    def test_non_ascii_utf8_preserved_across_stdio_cli_hooks_and_http(self) -> None:
        sample_subj = "Budget \u20b950,000 \u2265 threshold \u2014 phase 2"
        sample_body = "Cost \u20b91,250/mo, accuracy \u2265 95%, status \u2192 ready \U0001f680"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_store = AgentBusStore(repo)
            init_store.register_agent(agent_id="claude-main", client="claude")
            init_store.register_agent(agent_id="codex-nexarith", client="codex")
            init_store.close()

            # Strip PYTHONUTF8/PYTHONIOENCODING to reproduce Windows default cp1252 process startup
            clean_env = {
                k: v
                for k, v in __import__("os").environ.items()
                if k not in {"PYTHONUTF8", "PYTHONIOENCODING"}
            }
            clean_env["PYTHONPATH"] = str(SRC_DIR)
            clean_env["AGENTBUS_AUTO_START"] = "0"

            # 1. MCP stdio round-trip over raw binary UTF-8 pipes (NOT PYTHONUTF8=1)
            proc = subprocess.Popen(
                [sys.executable, "-m", "agent_bus", "mcp", "--repo", str(repo)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=clean_env,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                for req in (
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "message_send",
                            "arguments": {
                                "fromAgent": "claude-main",
                                "toAgent": "codex-nexarith",
                                "subject": sample_subj,
                                "body": sample_body,
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "message_inbox",
                            "arguments": {"agentId": "codex-nexarith", "unreadOnly": True},
                        },
                    },
                ):
                    proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                    proc.stdin.flush()

                responses: dict[int, dict[str, Any]] = {}
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and len(responses) < 3:
                    raw_line = proc.stdout.readline()
                    if not raw_line:
                        break
                    parsed = json.loads(raw_line.decode("utf-8"))
                    if "id" in parsed:
                        responses[parsed["id"]] = parsed

                self.assertIn(2, responses)
                self.assertIn(3, responses)
                inbox_payload = json.loads(responses[3]["result"]["content"][0]["text"])
                self.assertEqual(inbox_payload["messages"][0]["subject"], sample_subj)
                self.assertEqual(inbox_payload["messages"][0]["body"], sample_body)
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            # Verify stored SQLite text directly (no mojibake like \u00e2\u201a\u00b9)
            check_store = AgentBusStore(repo)
            try:
                stored = check_store.read_inbox(agent_id="codex-nexarith", unread_only=True)
                self.assertEqual(stored[0]["subject"], sample_subj)
                self.assertEqual(stored[0]["body"], sample_body)
            finally:
                check_store.close()

            # 2. CLI hook & msg inbox under clean cp1252-default environment preserve exact UTF-8 bytes
            hook_proc = subprocess.run(
                [sys.executable, "-m", "agent_bus", "hook", "--repo", str(repo), "--client", "codex", "--event", "UserPromptSubmit"],
                input=json.dumps({"thread_id": "t-utf8"}, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                env=clean_env,
                timeout=10,
            )
            self.assertEqual(hook_proc.returncode, 0)
            hook_json = json.loads(hook_proc.stdout.decode("utf-8"))
            ctx = hook_json["hookSpecificOutput"]["additionalContext"]
            self.assertIn(sample_subj, ctx)
            self.assertIn("\u20b91,250/mo", ctx)
            self.assertIn("\u2265 95%", ctx)

            # 3. HTTP /api/tool/message_send + /api/snapshot preserve real UTF-8 characters
            srv, tok, hstore, manifest = create_http_server(repo, host="127.0.0.1", port=0, auth_token="u8tok")
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/tool/message_send",
                    data=json.dumps(
                        {"fromAgent": "codex-nexarith", "toAgent": "claude-main", "subject": sample_subj, "body": sample_body},
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {tok}"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(res["result"]["subject"], sample_subj)
                    self.assertEqual(res["result"]["body"], sample_body)
            finally:
                srv.shutdown()
                srv.server_close()
                hstore.close()
                if manifest.exists():
                    manifest.unlink()


if __name__ == "__main__":
    unittest.main()
