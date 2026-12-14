"""Comprehensive unit and end-to-end tests for AgentBus mediator, MCP server, HTTP dashboard, and CLI."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_DIR))

from agent_bus.cli import main as cli_main
from agent_bus.mcp_app import AgentBusMcpApp, HybridStoreRouter
from agent_bus.server import create_http_server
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


if __name__ == "__main__":
    unittest.main()
