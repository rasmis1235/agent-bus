"""Comprehensive unit and end-to-end tests for AgentBus mediator, MCP server, HTTP dashboard, and CLI."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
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
from agent_bus.setup_wizard import run_auto_setup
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


if __name__ == "__main__":
    unittest.main()
