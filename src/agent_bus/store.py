"""SQLite WAL state engine + workspace zone overlap & markdown mirrors for AgentBus."""

from __future__ import annotations

import fnmatch
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

VALID_TASK_STATUSES = ("open", "in_progress", "handoff_ready", "in_review", "blocked", "done", "cancelled")
VALID_PRIORITIES = ("low", "medium", "high", "urgent")
VALID_CLAIM_MODES = ("exclusive", "shared")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_precise(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(val: str) -> datetime | None:
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(val, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def norm_path_pattern(raw: str) -> str:
    """Normalize a repo-relative path or glob pattern using forward slashes."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    return cleaned or "."


def _glob_stem(pattern: str) -> str:
    """Return the fixed directory/file prefix before the first wildcard token."""
    parts = pattern.split("/")
    prefix: list[str] = []
    for part in parts:
        if any(ch in part for ch in ("*", "?", "[")):
            break
        prefix.append(part)
    return "/".join(prefix)


def paths_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Determine if two repo-relative paths or glob patterns can refer to overlapping files."""
    a = norm_path_pattern(pattern_a)
    b = norm_path_pattern(pattern_b)
    if a == "." or b == "." or a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True

    stem_a = _glob_stem(a)
    stem_b = _glob_stem(b)
    if not stem_a or not stem_b:
        # Top-level wildcard such as `*.py` could overlap top-level or nested files
        return True
    if stem_a == stem_b:
        return True
    if stem_a.startswith(stem_b + "/") or stem_b.startswith(stem_a + "/"):
        return True
    # Also handle `src/**` vs `src/api/auth.py`
    base_a = a.rstrip("/*")
    base_b = b.rstrip("/*")
    if base_a and base_b and (
        base_a == base_b
        or base_a.startswith(base_b + "/")
        or base_b.startswith(base_a + "/")
    ):
        return True
    return False


class AgentBusStore:
    """Thread- and multi-process-safe SQLite WAL mediator store for a repository."""

    def __init__(self, repo_dir: Path, sync_markdown: bool = True) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.bus_dir = self.repo_dir / ".agentbus"
        self.bus_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.bus_dir / "bus.db"
        self.sync_markdown = sync_markdown
        self._lock = threading.RLock()
        self._event_cv = threading.Condition()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000;")
        mode_row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        if not mode_row or str(mode_row[0]).lower() != "wal":
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
                self._conn.execute("COMMIT;")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise
        with self._event_cv:
            self._event_cv.notify_all()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    client TEXT NOT NULL DEFAULT 'unknown',
                    account_label TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT '',
                    capabilities TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'online',
                    working_on TEXT NOT NULL DEFAULT '',
                    current_task_id TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    registered_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    created_by TEXT NOT NULL,
                    assigned_to TEXT NOT NULL DEFAULT 'unassigned',
                    claimed_by TEXT NOT NULL DEFAULT '',
                    paths TEXT NOT NULL DEFAULT '[]',
                    tags TEXT NOT NULL DEFAULT '[]',
                    acceptance_criteria TEXT NOT NULL DEFAULT '',
                    blocker TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS path_claims (
                    claim_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    path_pattern TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'exclusive',
                    reason TEXT NOT NULL DEFAULT '',
                    claimed_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    from_agent TEXT NOT NULL,
                    to_agent TEXT NOT NULL,
                    subject TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS message_acks (
                    message_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    acked_at TEXT NOT NULL,
                    PRIMARY KEY (message_id, agent_id)
                );

                CREATE TABLE IF NOT EXISTS memory_entries (
                    mem_key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    author TEXT NOT NULL DEFAULT 'system',
                    tags TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS changelog (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    files TEXT NOT NULL DEFAULT '[]',
                    task_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_checkpoints (
                    checkpoint_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    progress_pct INTEGER NOT NULL DEFAULT 0,
                    completed_steps TEXT NOT NULL DEFAULT '[]',
                    remaining_steps TEXT NOT NULL DEFAULT '[]',
                    current_file TEXT NOT NULL DEFAULT '',
                    current_location TEXT NOT NULL DEFAULT '',
                    files_modified TEXT NOT NULL DEFAULT '[]',
                    next_action TEXT NOT NULL DEFAULT '',
                    verification_state TEXT NOT NULL DEFAULT '',
                    working_branch TEXT NOT NULL DEFAULT '',
                    limit_reason TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_watchers (
                    task_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (task_id, agent_id)
                );

                CREATE TABLE IF NOT EXISTS agent_triggers (
                    agent_id TEXT PRIMARY KEY,
                    webhook_url TEXT NOT NULL DEFAULT '',
                    cli_cmd TEXT NOT NULL DEFAULT '',
                    events TEXT NOT NULL DEFAULT '["task.done","task.in_review","task.blocked","task.handoff_limit","message.sent"]',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bus_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    from_agent TEXT NOT NULL DEFAULT '',
                    to_agent TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS message_deliveries (
                    delivery_id TEXT PRIMARY KEY,
                    message_id TEXT NOT NULL,
                    target_agent TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'bus',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    next_attempt_at TEXT NOT NULL,
                    last_error TEXT NOT NULL DEFAULT '',
                    last_response TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    delivered_at TEXT NOT NULL DEFAULT '',
                    acked_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE (message_id, target_agent)
                );
                """
            )

    def _emit_event(
        self,
        conn: sqlite3.Connection,
        *,
        event_type: str,
        task_id: str = "",
        from_agent: str = "",
        to_agent: str = "",
        payload: dict[str, Any] | None = None,
        now: str | None = None,
    ) -> int:
        ts = now or _iso()
        cur = conn.execute(
            "INSERT INTO bus_events (event_type, task_id, from_agent, to_agent, payload, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (event_type, task_id, from_agent, to_agent, json.dumps(payload or {}), ts),
        )
        return int(cur.lastrowid or 0)

    def _enqueue_deliveries(
        self,
        conn: sqlite3.Connection,
        *,
        message_id: str,
        from_agent: str,
        to_agent: str,
        now: str,
        max_attempts: int = 5,
    ) -> list[str]:
        """Resolve concrete delivery recipients and create pending delivery rows."""
        raw_target = to_agent.strip() or "all"
        if raw_target in {"all", "*", "any"}:
            agent_rows = conn.execute("SELECT agent_id FROM agents").fetchall()
            trig_rows = conn.execute("SELECT agent_id FROM agent_triggers WHERE enabled = 1").fetchall()
            candidates = sorted(
                {
                    r["agent_id"]
                    for r in [*agent_rows, *trig_rows]
                    if r["agent_id"] and r["agent_id"] != from_agent
                }
            )
            recipients = candidates or ["all"]
        else:
            recipients = [t.strip() for t in raw_target.split(",") if t.strip() and t.strip() != from_agent]

        due_ts = _iso_precise()
        enqueued: list[str] = []
        for target in recipients:
            did = f"D-{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT OR IGNORE INTO message_deliveries
                    (delivery_id, message_id, target_agent, channel, status, attempt_count, max_attempts, next_attempt_at, last_error, last_response, created_at, delivered_at, acked_at, updated_at)
                VALUES (?, ?, ?, 'bus', 'pending', 0, ?, ?, '', '', ?, '', '', ?)
                """,
                (did, message_id, target, max(1, max_attempts), due_ts, now, now),
            )
            enqueued.append(target)
        return enqueued

    def _insert_message(
        self,
        conn: sqlite3.Connection,
        *,
        from_agent: str,
        to_agent: str,
        subject: str,
        body: str,
        task_id: str = "",
        priority: str = "normal",
        now: str | None = None,
        max_attempts: int = 5,
    ) -> tuple[str, list[str]]:
        """Insert a message row and enqueue automatic delivery tracking for each recipient."""
        mid = f"M-{uuid.uuid4().hex[:8]}"
        ts = now or _iso()
        sender = from_agent.strip() or "unknown"
        recipient = to_agent.strip() or "all"
        conn.execute(
            "INSERT INTO messages (message_id, from_agent, to_agent, subject, body, task_id, priority, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (mid, sender, recipient, subject.strip(), body.strip(), task_id.strip(), priority, ts),
        )
        enqueued = self._enqueue_deliveries(
            conn,
            message_id=mid,
            from_agent=sender,
            to_agent=recipient,
            now=ts,
            max_attempts=max_attempts,
        )
        return mid, enqueued

    def _purge_expired_claims(self, conn: sqlite3.Connection) -> None:
        now_s = _iso()
        conn.execute("DELETE FROM path_claims WHERE expires_at <= ?", (now_s,))

    def _row_to_agent(self, row: sqlite3.Row) -> dict[str, Any]:
        last_seen = _parse_iso(row["last_seen_at"])
        stale = bool(last_seen and (_utc_now() - last_seen) > timedelta(minutes=15))
        return {
            "agentId": row["agent_id"],
            "client": row["client"],
            "accountLabel": row["account_label"],
            "branch": row["branch"],
            "capabilities": json.loads(row["capabilities"]),
            "status": "stale" if stale and row["status"] != "offline" else row["status"],
            "workingOn": row["working_on"],
            "currentTaskId": row["current_task_id"],
            "note": row["note"],
            "registeredAt": row["registered_at"],
            "lastSeenAt": row["last_seen_at"],
        }

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "taskId": row["task_id"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "priority": row["priority"],
            "createdBy": row["created_by"],
            "assignedTo": row["assigned_to"],
            "claimedBy": row["claimed_by"],
            "paths": json.loads(row["paths"]),
            "tags": json.loads(row["tags"]),
            "acceptanceCriteria": row["acceptance_criteria"],
            "blocker": row["blocker"],
            "summary": row["summary"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def _sync_markdown_mirrors(self) -> None:
        if not self.sync_markdown:
            return
        snap = self.snapshot(changelog_limit=40, message_limit=20)

        # MEMORY.md
        mem_lines = [f"# AgentBus Shared Memory (`{self.repo_dir.name}`)", ""]
        if not snap["memory"]:
            mem_lines.append("_No shared memory entries recorded yet._")
        else:
            for item in snap["memory"]:
                tags_s = f" `{', '.join(item['tags'])}`" if item["tags"] else ""
                mem_lines.append(
                    f"- **[{item['category']}] `{item['key']}`**{tags_s} _(by `{item['author']}`, {item['updatedAt']})_: {item['value']}"
                )
        (self.bus_dir / "MEMORY.md").write_text("\n".join(mem_lines) + "\n", encoding="utf-8")

        # AGENTBUS_CHANGELOG.md
        ch_lines = [f"# AgentBus Changelog (`{self.repo_dir.name}`)", ""]
        if not snap["changelog"]:
            ch_lines.append("_No changelog events recorded yet._")
        else:
            for ev in snap["changelog"]:
                files_s = f" | files: `{', '.join(ev['files'])}`" if ev["files"] else ""
                task_s = f" | task: `{ev['taskId']}`" if ev["taskId"] else ""
                ch_lines.append(
                    f"- `{ev['createdAt']}` **`{ev['agentId']}`** `{ev['action']}` — {ev['summary']}{task_s}{files_s}"
                )
        (self.bus_dir / "AGENTBUS_CHANGELOG.md").write_text("\n".join(ch_lines) + "\n", encoding="utf-8")

        # WORKSPACE_MAP.md
        wm_lines = [
            f"# AgentBus Workspace & Task Map (`{self.repo_dir.name}`)",
            "",
            "## Active Agents",
        ]
        if not snap["agents"]:
            wm_lines.append("_No agents registered yet._")
        else:
            for a in snap["agents"]:
                acct = f" ({a['accountLabel']})" if a["accountLabel"] else ""
                work = f" — working on: {a['workingOn']}" if a["workingOn"] else ""
                wm_lines.append(f"- **`{a['agentId']}`** [{a['client']}{acct}] `{a['status']}`{work}")

        wm_lines.extend(["", "## Path Locks / Zones"])
        if not snap["pathClaims"]:
            wm_lines.append("_No active path claims._")
        else:
            for c in snap["pathClaims"]:
                wm_lines.append(
                    f"- `{c['pathPattern']}` -> **`{c['agentId']}`** ({c['mode']}, until `{c['expiresAt']}`)"
                )

        wm_lines.extend(["", "## Tasks"])
        if not snap["tasks"]:
            wm_lines.append("_No tasks on board._")
        else:
            for t in snap["tasks"]:
                owner = t["claimedBy"] or t["assignedTo"]
                wm_lines.append(
                    f"- `{t['taskId']}` [{t['status']} / {t['priority']}] **{t['title']}** (owner: `{owner}`)"
                )
        (self.bus_dir / "WORKSPACE_MAP.md").write_text("\n".join(wm_lines) + "\n", encoding="utf-8")

        # AGENTBUS_CHECKPOINTS.md
        cp_lines = [f"# AgentBus Checkpoints & Handoffs (`{self.repo_dir.name}`)", ""]
        if not snap.get("checkpoints"):
            cp_lines.append("_No mid-work checkpoints recorded yet._")
        else:
            for cp in snap["checkpoints"]:
                reason_s = f" | limit: `{cp['limitReason']}`" if cp["limitReason"] else ""
                loc_s = f" | at: `{cp['currentFile']}` ({cp['currentLocation']})" if cp["currentFile"] else ""
                cp_lines.append(
                    f"- `{cp['createdAt']}` **`{cp['taskId']}`** ({cp['progressPct']}% by `{cp['agentId']}`{reason_s}{loc_s}) -> next: {cp['nextAction'] or '(none)'}"
                )
        (self.bus_dir / "AGENTBUS_CHECKPOINTS.md").write_text("\n".join(cp_lines) + "\n", encoding="utf-8")

    # ── Agents ──────────────────────────────────────────────────────────────

    def register_agent(
        self,
        *,
        agent_id: str,
        client: str = "unknown",
        account_label: str = "",
        branch: str = "",
        capabilities: list[str] | None = None,
        status: str = "online",
        working_on: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        aid = agent_id.strip()
        if not aid:
            raise ValueError("agent_id is required")
        now = _iso()
        caps_json = json.dumps(capabilities or [])
        with self._write_tx() as conn:
            existing = conn.execute("SELECT registered_at, current_task_id FROM agents WHERE agent_id = ?", (aid,)).fetchone()
            reg_at = existing["registered_at"] if existing else now
            cur_task = existing["current_task_id"] if existing else ""
            conn.execute(
                """
                INSERT INTO agents (agent_id, client, account_label, branch, capabilities, status, working_on, current_task_id, note, registered_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    client = excluded.client,
                    account_label = CASE WHEN excluded.account_label != '' THEN excluded.account_label ELSE agents.account_label END,
                    branch = CASE WHEN excluded.branch != '' THEN excluded.branch ELSE agents.branch END,
                    capabilities = CASE WHEN excluded.capabilities != '[]' THEN excluded.capabilities ELSE agents.capabilities END,
                    status = excluded.status,
                    working_on = CASE WHEN excluded.working_on != '' THEN excluded.working_on ELSE agents.working_on END,
                    note = CASE WHEN excluded.note != '' THEN excluded.note ELSE agents.note END,
                    last_seen_at = excluded.last_seen_at
                """,
                (aid, client, account_label, branch, caps_json, status, working_on, cur_task, note, reg_at, now),
            )
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (aid,)).fetchone()
        self._sync_markdown_mirrors()
        return self._row_to_agent(row)

    def heartbeat(
        self,
        *,
        agent_id: str,
        status: str | None = None,
        working_on: str | None = None,
        current_task_id: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        now = _iso()
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO agents (agent_id, client, status, working_on, current_task_id, branch, registered_at, last_seen_at)
                    VALUES (?, 'unknown', ?, ?, ?, ?, ?, ?)
                    """,
                    (agent_id, status or "online", working_on or "", current_task_id or "", branch or "", now, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE agents SET
                        status = COALESCE(?, status),
                        working_on = COALESCE(?, working_on),
                        current_task_id = COALESCE(?, current_task_id),
                        branch = COALESCE(?, branch),
                        last_seen_at = ?
                    WHERE agent_id = ?
                    """,
                    (status, working_on, current_task_id, branch, now, agent_id),
                )
            updated = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        self._sync_markdown_mirrors()
        return self._row_to_agent(updated)

    def list_agents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM agents ORDER BY last_seen_at DESC").fetchall()
        return [self._row_to_agent(r) for r in rows]

    # ── Tasks ───────────────────────────────────────────────────────────────

    def create_task(
        self,
        *,
        title: str,
        created_by: str,
        description: str = "",
        assigned_to: str = "unassigned",
        priority: str = "medium",
        paths: list[str] | None = None,
        tags: list[str] | None = None,
        acceptance_criteria: str = "",
        watchers: list[str] | None = None,
    ) -> dict[str, Any]:
        if not title.strip():
            raise ValueError("title is required")
        prio = priority if priority in VALID_PRIORITIES else "medium"
        task_id = f"T-{uuid.uuid4().hex[:8]}"
        now = _iso()
        creator = created_by.strip() or "unknown"
        assignee = assigned_to.strip() or "unassigned"
        normed_paths = [norm_path_pattern(p) for p in (paths or []) if p.strip()]
        watcher_set = {creator}
        for w in (watchers or []):
            if w.strip():
                watcher_set.add(w.strip())

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (task_id, title, description, status, priority, created_by, assigned_to, claimed_by, paths, tags, acceptance_criteria, created_at, updated_at)
                VALUES (?, ?, ?, 'open', ?, ?, ?, '', ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    title.strip(),
                    description.strip(),
                    prio,
                    creator,
                    assignee,
                    json.dumps(normed_paths),
                    json.dumps(tags or []),
                    acceptance_criteria.strip(),
                    now,
                    now,
                ),
            )
            for w in sorted(watcher_set):
                conn.execute(
                    "INSERT OR IGNORE INTO task_watchers (task_id, agent_id, created_at) VALUES (?, ?, ?)",
                    (task_id, w, now),
                )
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, 'task.create', ?, ?, ?, ?)",
                (creator, f"Created task '{title.strip()}' -> {assignee}", json.dumps(normed_paths), task_id, now),
            )
            if assignee and assignee not in {"unassigned", "any", creator}:
                self._insert_message(
                    conn,
                    from_agent=creator,
                    to_agent=assignee,
                    subject=f"New task assigned: {title.strip()}",
                    body=description.strip() or f"Task {task_id} assigned to you.",
                    task_id=task_id,
                    priority="high" if prio in {"high", "urgent"} else "normal",
                    now=now,
                )
            self._emit_event(
                conn,
                event_type="task.created",
                task_id=task_id,
                from_agent=creator,
                to_agent=assignee,
                payload={"title": title.strip(), "priority": prio, "watchers": sorted(watcher_set)},
                now=now,
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self._sync_markdown_mirrors()
        return self._row_to_task(row)

    def claim_task(self, *, task_id: str, agent_id: str) -> dict[str, Any]:
        now = _iso()
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            if row["status"] in {"done", "cancelled"}:
                raise ValueError(f"Cannot claim task {task_id} in status '{row['status']}'")
            if row["claimed_by"] and row["claimed_by"] != agent_id and row["status"] == "in_progress":
                raise RuntimeError(f"Task {task_id} is already claimed and in_progress by '{row['claimed_by']}'")
            conn.execute(
                """
                UPDATE tasks SET status = 'in_progress', claimed_by = ?, assigned_to = ?, updated_at = ?
                WHERE task_id = ? AND (claimed_by = '' OR claimed_by = ? OR status != 'in_progress')
                """,
                (agent_id, agent_id, now, task_id, agent_id),
            )
            conn.execute(
                "UPDATE agents SET current_task_id = ?, status = 'working', working_on = ?, last_seen_at = ? WHERE agent_id = ?",
                (task_id, row["title"], now, agent_id),
            )
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, 'task.claim', ?, ?, ?, ?)",
                (agent_id, f"Claimed task '{row['title']}'", row["paths"], task_id, now),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self._sync_markdown_mirrors()
        return self._row_to_task(updated)

    def delegate_task(self, *, task_id: str, from_agent: str, to_agent: str, handoff_note: str = "") -> dict[str, Any]:
        now = _iso()
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            new_status = "open" if row["status"] == "in_progress" else row["status"]
            conn.execute(
                "UPDATE tasks SET assigned_to = ?, claimed_by = '', status = ?, updated_at = ? WHERE task_id = ?",
                (to_agent, new_status, now, task_id),
            )
            conn.execute(
                "INSERT OR IGNORE INTO task_watchers (task_id, agent_id, created_at) VALUES (?, ?, ?)",
                (task_id, from_agent, now),
            )
            self._insert_message(
                conn,
                from_agent=from_agent,
                to_agent=to_agent,
                subject=f"Task handoff ({task_id}): {row['title']}",
                body=handoff_note or f"{from_agent} handed off task {task_id} to you.",
                task_id=task_id,
                priority="high",
                now=now,
            )
            self._emit_event(
                conn,
                event_type="task.delegated",
                task_id=task_id,
                from_agent=from_agent,
                to_agent=to_agent,
                payload={"title": row["title"], "note": handoff_note},
                now=now,
            )
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, 'task.delegate', ?, ?, ?, ?)",
                (from_agent, f"Delegated '{row['title']}' to {to_agent}", row["paths"], task_id, now),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self._sync_markdown_mirrors()
        return self._row_to_task(updated)

    def update_task(
        self,
        *,
        task_id: str,
        agent_id: str,
        status: str | None = None,
        summary: str | None = None,
        files_changed: list[str] | None = None,
        blocker: str | None = None,
        release_claims: bool = False,
        notify_watchers: bool = True,
    ) -> dict[str, Any]:
        if status is not None and status not in VALID_TASK_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Expected one of {VALID_TASK_STATUSES}")
        now = _iso()
        normed_files = [norm_path_pattern(f) for f in (files_changed or []) if f.strip()]
        auto_pinged: list[str] = []
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Task not found: {task_id}")
            new_status = status or row["status"]
            conn.execute(
                """
                UPDATE tasks SET
                    status = ?,
                    summary = COALESCE(?, summary),
                    blocker = COALESCE(?, blocker),
                    updated_at = ?
                WHERE task_id = ?
                """,
                (new_status, summary, blocker, now, task_id),
            )
            if new_status in {"done", "cancelled"}:
                conn.execute(
                    "UPDATE agents SET current_task_id = '', status = 'online', working_on = '', last_seen_at = ? WHERE agent_id = ? AND current_task_id = ?",
                    (now, agent_id, task_id),
                )
            if release_claims:
                conn.execute("DELETE FROM path_claims WHERE agent_id = ?", (agent_id,))
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    agent_id,
                    f"task.{new_status}",
                    summary or f"Updated task '{row['title']}' -> {new_status}",
                    json.dumps(normed_files or json.loads(row["paths"])),
                    task_id,
                    now,
                ),
            )
            if notify_watchers and new_status in {"done", "in_review", "blocked", "handoff_ready", "cancelled"}:
                w_rows = conn.execute("SELECT agent_id FROM task_watchers WHERE task_id = ?", (task_id,)).fetchall()
                targets = {r["agent_id"] for r in w_rows}
                if row["created_by"]:
                    targets.add(row["created_by"])
                targets.discard(agent_id)
                targets.discard("unknown")
                for target in sorted(targets):
                    self._insert_message(
                        conn,
                        from_agent=agent_id,
                        to_agent=target,
                        subject=f"[AUTO-PING] Task {task_id} -> {new_status}: {row['title']}",
                        body=summary or f"Agent '{agent_id}' updated task {task_id} ('{row['title']}') to '{new_status}'.",
                        task_id=task_id,
                        priority="high",
                        now=now,
                    )
                    auto_pinged.append(target)

                ev_type = f"task.{new_status}"
                self._emit_event(
                    conn,
                    event_type=ev_type,
                    task_id=task_id,
                    from_agent=agent_id,
                    to_agent=",".join(auto_pinged) if auto_pinged else "all",
                    payload={
                        "title": row["title"],
                        "status": new_status,
                        "summary": summary or "",
                        "filesChanged": normed_files,
                        "autoPingedAgents": auto_pinged,
                    },
                    now=now,
                )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self._sync_markdown_mirrors()
        out = self._row_to_task(updated)
        out["autoPingedAgents"] = auto_pinged
        return out

    def list_tasks(self, *, status: str = "", assigned_to: str = "", limit: int = 100) -> list[dict[str, Any]]:
        query = "SELECT * FROM tasks WHERE 1=1"
        args: list[Any] = []
        if status:
            query += " AND status = ?"
            args.append(status)
        if assigned_to:
            query += " AND (assigned_to = ? OR claimed_by = ?)"
            args.extend([assigned_to, assigned_to])
        query += " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, updated_at DESC LIMIT ?"
        args.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [self._row_to_task(r) for r in rows]

    # ── Path Locks / Workspace Zones ────────────────────────────────────────

    def claim_paths(
        self,
        *,
        agent_id: str,
        paths: list[str],
        mode: str = "exclusive",
        ttl_minutes: int = 30,
        reason: str = "",
    ) -> dict[str, Any]:
        if mode not in VALID_CLAIM_MODES:
            raise ValueError(f"mode must be one of {VALID_CLAIM_MODES}")
        cleaned = [norm_path_pattern(p) for p in paths if p.strip()]
        if not cleaned:
            raise ValueError("At least one path or glob pattern is required")

        now_dt = _utc_now()
        now_s = _iso(now_dt)
        exp_s = _iso(now_dt + timedelta(minutes=max(1, ttl_minutes)))

        with self._write_tx() as conn:
            self._purge_expired_claims(conn)
            existing = conn.execute("SELECT * FROM path_claims").fetchall()
            conflicts: list[dict[str, Any]] = []
            for p in cleaned:
                for ex in existing:
                    if ex["agent_id"] == agent_id:
                        continue
                    if ex["mode"] == "shared" and mode == "shared":
                        continue
                    if paths_overlap(p, ex["path_pattern"]):
                        conflicts.append(
                            {
                                "requestedPath": p,
                                "heldPath": ex["path_pattern"],
                                "heldBy": ex["agent_id"],
                                "mode": ex["mode"],
                                "reason": ex["reason"],
                                "expiresAt": ex["expires_at"],
                            }
                        )
            if conflicts:
                return {"granted": False, "conflicts": conflicts}

            granted: list[dict[str, Any]] = []
            for p in cleaned:
                conn.execute(
                    "DELETE FROM path_claims WHERE agent_id = ? AND path_pattern = ?",
                    (agent_id, p),
                )
                cid = f"C-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """
                    INSERT INTO path_claims (claim_id, agent_id, path_pattern, mode, reason, claimed_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, agent_id, p, mode, reason, now_s, exp_s),
                )
                granted.append(
                    {
                        "claimId": cid,
                        "agentId": agent_id,
                        "pathPattern": p,
                        "mode": mode,
                        "reason": reason,
                        "expiresAt": exp_s,
                    }
                )
        self._sync_markdown_mirrors()
        return {"granted": True, "claims": granted, "conflicts": []}

    def release_paths(self, *, agent_id: str, paths: list[str] | None = None) -> dict[str, Any]:
        with self._write_tx() as conn:
            if paths:
                cleaned = [norm_path_pattern(p) for p in paths if p.strip()]
                removed = 0
                for p in cleaned:
                    cur = conn.execute(
                        "DELETE FROM path_claims WHERE agent_id = ? AND path_pattern = ?",
                        (agent_id, p),
                    )
                    removed += cur.rowcount
            else:
                cur = conn.execute("DELETE FROM path_claims WHERE agent_id = ?", (agent_id,))
                removed = cur.rowcount
        self._sync_markdown_mirrors()
        return {"agentId": agent_id, "releasedCount": removed}

    def check_paths(self, *, paths: list[str], requester: str = "") -> dict[str, Any]:
        cleaned = [norm_path_pattern(p) for p in paths if p.strip()]
        with self._write_tx() as conn:
            self._purge_expired_claims(conn)
            claims = conn.execute("SELECT * FROM path_claims").fetchall()
        overlaps: list[dict[str, Any]] = []
        for p in cleaned:
            for c in claims:
                if requester and c["agent_id"] == requester:
                    continue
                if paths_overlap(p, c["path_pattern"]):
                    overlaps.append(
                        {
                            "path": p,
                            "heldPath": c["path_pattern"],
                            "heldBy": c["agent_id"],
                            "mode": c["mode"],
                            "reason": c["reason"],
                            "expiresAt": c["expires_at"],
                        }
                    )
        return {"clear": len(overlaps) == 0, "overlaps": overlaps}

    # ── Messages ────────────────────────────────────────────────────────────

    def send_message(
        self,
        *,
        from_agent: str,
        to_agent: str = "all",
        body: str,
        subject: str = "",
        task_id: str = "",
        priority: str = "normal",
    ) -> dict[str, Any]:
        if not body.strip():
            raise ValueError("body is required")
        now = _iso()
        sender = from_agent.strip() or "unknown"
        recipient = to_agent.strip() or "all"
        with self._write_tx() as conn:
            mid, delivery_targets = self._insert_message(
                conn,
                from_agent=sender,
                to_agent=recipient,
                subject=subject,
                body=body,
                task_id=task_id,
                priority=priority,
                now=now,
            )
            self._emit_event(
                conn,
                event_type="message.sent",
                task_id=task_id.strip(),
                from_agent=sender,
                to_agent=recipient,
                payload={
                    "messageId": mid,
                    "subject": subject.strip(),
                    "body": body.strip(),
                    "priority": priority,
                    "deliveryTargets": delivery_targets,
                },
                now=now,
            )
        return {
            "messageId": mid,
            "fromAgent": sender,
            "toAgent": recipient,
            "subject": subject.strip(),
            "body": body.strip(),
            "taskId": task_id.strip(),
            "priority": priority,
            "deliveryTargets": delivery_targets,
            "createdAt": now,
        }

    def read_inbox(self, *, agent_id: str, unread_only: bool = True, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.*, a.acked_at IS NOT NULL AS is_acked
                FROM messages m
                LEFT JOIN message_acks a
                  ON m.message_id = a.message_id AND a.agent_id = ?
                WHERE (m.to_agent = ? OR m.to_agent = 'all')
                  AND m.from_agent != ?
                ORDER BY m.created_at DESC
                LIMIT ?
                """,
                (agent_id, agent_id, agent_id, max(1, limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            acked = bool(r["is_acked"])
            if unread_only and acked:
                continue
            out.append(
                {
                    "messageId": r["message_id"],
                    "fromAgent": r["from_agent"],
                    "toAgent": r["to_agent"],
                    "subject": r["subject"],
                    "body": r["body"],
                    "taskId": r["task_id"],
                    "priority": r["priority"],
                    "acked": acked,
                    "createdAt": r["created_at"],
                }
            )
        return out

    def ack_messages(self, *, agent_id: str, message_ids: list[str]) -> dict[str, Any]:
        now = _iso()
        count = 0
        acked_ids: list[str] = []
        with self._write_tx() as conn:
            for mid in message_ids:
                cleaned = mid.strip()
                if not cleaned:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO message_acks (message_id, agent_id, acked_at) VALUES (?, ?, ?)",
                    (cleaned, agent_id, now),
                )
                conn.execute(
                    """
                    UPDATE message_deliveries
                    SET status = 'acked', acked_at = ?, updated_at = ?
                    WHERE message_id = ? AND (target_agent = ? OR target_agent = 'all')
                    """,
                    (now, now, cleaned, agent_id),
                )
                self._emit_event(
                    conn,
                    event_type="delivery.acked",
                    from_agent=agent_id,
                    to_agent="all",
                    payload={"messageId": cleaned, "agentId": agent_id, "ackedAt": now},
                    now=now,
                )
                acked_ids.append(cleaned)
                count += 1
        return {"agentId": agent_id, "ackedCount": count, "ackedMessageIds": acked_ids}

    def ack_delivery(
        self,
        *,
        agent_id: str,
        delivery_id: str = "",
        message_id: str = "",
    ) -> dict[str, Any]:
        """Acknowledge receipt of a delivery or message, stopping pending retries."""
        did = delivery_id.strip()
        mid = message_id.strip()
        if not did and not mid:
            raise ValueError("Provide either deliveryId or messageId")
        now = _iso()
        with self._write_tx() as conn:
            if did:
                row = conn.execute("SELECT * FROM message_deliveries WHERE delivery_id = ?", (did,)).fetchone()
                if row is None:
                    raise ValueError(f"Delivery not found: {did}")
                mid = str(row["message_id"])
            conn.execute(
                "INSERT OR IGNORE INTO message_acks (message_id, agent_id, acked_at) VALUES (?, ?, ?)",
                (mid, agent_id, now),
            )
            if did:
                conn.execute(
                    "UPDATE message_deliveries SET status = 'acked', acked_at = ?, updated_at = ? WHERE delivery_id = ?",
                    (now, now, did),
                )
            else:
                conn.execute(
                    """
                    UPDATE message_deliveries
                    SET status = 'acked', acked_at = ?, updated_at = ?
                    WHERE message_id = ? AND (target_agent = ? OR target_agent = 'all')
                    """,
                    (now, now, mid, agent_id),
                )
            self._emit_event(
                conn,
                event_type="delivery.acked",
                from_agent=agent_id,
                to_agent="all",
                payload={"deliveryId": did, "messageId": mid, "agentId": agent_id, "ackedAt": now},
                now=now,
            )
        return {"ok": True, "agentId": agent_id, "deliveryId": did, "messageId": mid, "status": "acked", "ackedAt": now}

    @staticmethod
    def _row_to_delivery(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "deliveryId": row["delivery_id"],
            "messageId": row["message_id"],
            "targetAgent": row["target_agent"],
            "channel": row["channel"],
            "status": row["status"],
            "attemptCount": int(row["attempt_count"]),
            "maxAttempts": int(row["max_attempts"]),
            "nextAttemptAt": row["next_attempt_at"],
            "lastError": row["last_error"],
            "lastResponse": row["last_response"],
            "createdAt": row["created_at"],
            "deliveredAt": row["delivered_at"],
            "ackedAt": row["acked_at"],
            "updatedAt": row["updated_at"],
        }

    def claim_due_deliveries(self, *, limit: int = 25) -> list[dict[str, Any]]:
        """Atomically claim pending/retrying deliveries whose backoff window has elapsed."""
        now_precise = _iso_precise()
        now_iso = _iso()
        claimed: list[dict[str, Any]] = []
        with self._write_tx() as conn:
            rows = conn.execute(
                """
                SELECT d.*, m.from_agent, m.to_agent, m.subject, m.body, m.task_id, m.priority
                FROM message_deliveries d
                JOIN messages m ON d.message_id = m.message_id
                WHERE d.status IN ('pending', 'retrying')
                  AND d.next_attempt_at <= ?
                ORDER BY d.next_attempt_at ASC, d.created_at ASC
                LIMIT ?
                """,
                (now_precise, max(1, limit)),
            ).fetchall()
            for r in rows:
                new_attempt = int(r["attempt_count"]) + 1
                conn.execute(
                    """
                    UPDATE message_deliveries
                    SET status = 'delivering', attempt_count = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (new_attempt, now_iso, r["delivery_id"]),
                )
                item = self._row_to_delivery(r)
                item["status"] = "delivering"
                item["attemptCount"] = new_attempt
                item["fromAgent"] = r["from_agent"]
                item["toAgent"] = r["to_agent"]
                item["subject"] = r["subject"]
                item["body"] = r["body"]
                item["taskId"] = r["task_id"]
                item["priority"] = r["priority"]
                claimed.append(item)
        return claimed

    def record_delivery_attempt(
        self,
        delivery_id: str,
        *,
        success: bool,
        channel: str = "",
        response: str = "",
        error: str = "",
        retry_delay_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Record the outcome of a delivery attempt, scheduling exponential retry on failure."""
        now_dt = _utc_now()
        now_iso = _iso(now_dt)
        with self._write_tx() as conn:
            row = conn.execute(
                """
                SELECT d.*, m.from_agent, m.subject, m.body, m.task_id, m.priority
                FROM message_deliveries d
                JOIN messages m ON d.message_id = m.message_id
                WHERE d.delivery_id = ?
                """,
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Delivery not found: {delivery_id}")
            if row["status"] == "acked":
                return self._row_to_delivery(row)

            attempts = int(row["attempt_count"])
            max_attempts = int(row["max_attempts"])
            chan = channel.strip() or row["channel"] or "bus"

            if success:
                conn.execute(
                    """
                    UPDATE message_deliveries
                    SET status = 'delivered', channel = ?, last_error = '', last_response = ?, delivered_at = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (chan, response[:500], now_iso, now_iso, delivery_id),
                )
                payload = {
                    "deliveryId": delivery_id,
                    "messageId": row["message_id"],
                    "targetAgent": row["target_agent"],
                    "fromAgent": row["from_agent"],
                    "channel": chan,
                    "attempt": attempts,
                    "subject": row["subject"],
                    "snippet": str(row["body"])[:180],
                    "priority": row["priority"],
                    "response": response[:240],
                }
                self._emit_event(
                    conn,
                    event_type="delivery.delivered",
                    task_id=row["task_id"],
                    from_agent=row["from_agent"],
                    to_agent=row["target_agent"],
                    payload=payload,
                    now=now_iso,
                )
                self._emit_event(
                    conn,
                    event_type="ping.visible",
                    task_id=row["task_id"],
                    from_agent=row["from_agent"],
                    to_agent=row["target_agent"],
                    payload={
                        **payload,
                        "title": f"[PING -> {row['target_agent']}] {row['subject'] or 'New message from ' + row['from_agent']}",
                    },
                    now=now_iso,
                )
            else:
                if attempts < max_attempts:
                    delay_s = float(retry_delay_seconds) if retry_delay_seconds is not None else min(60.0, float(2 ** max(0, attempts - 1)))
                    next_dt = now_dt + timedelta(seconds=max(0.05, delay_s))
                    next_at = _iso_precise(next_dt)
                    conn.execute(
                        """
                        UPDATE message_deliveries
                        SET status = 'retrying', channel = ?, last_error = ?, next_attempt_at = ?, updated_at = ?
                        WHERE delivery_id = ?
                        """,
                        (chan, error[:500], next_at, now_iso, delivery_id),
                    )
                    self._emit_event(
                        conn,
                        event_type="delivery.retry_scheduled",
                        task_id=row["task_id"],
                        from_agent=row["from_agent"],
                        to_agent=row["target_agent"],
                        payload={
                            "deliveryId": delivery_id,
                            "messageId": row["message_id"],
                            "attempt": attempts,
                            "maxAttempts": max_attempts,
                            "nextAttemptAt": next_at,
                            "error": error[:240],
                        },
                        now=now_iso,
                    )
                else:
                    conn.execute(
                        """
                        UPDATE message_deliveries
                        SET status = 'failed', channel = ?, last_error = ?, updated_at = ?
                        WHERE delivery_id = ?
                        """,
                        (chan, error[:500], now_iso, delivery_id),
                    )
                    self._emit_event(
                        conn,
                        event_type="delivery.failed",
                        task_id=row["task_id"],
                        from_agent=row["from_agent"],
                        to_agent=row["target_agent"],
                        payload={
                            "deliveryId": delivery_id,
                            "messageId": row["message_id"],
                            "attempt": attempts,
                            "maxAttempts": max_attempts,
                            "error": error[:240],
                        },
                        now=now_iso,
                    )
            updated = conn.execute("SELECT * FROM message_deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        return self._row_to_delivery(updated)

    def list_deliveries(
        self,
        *,
        target_agent: str = "",
        status: str = "",
        message_id: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM message_deliveries WHERE 1=1"
        args: list[Any] = []
        if target_agent:
            sql += " AND (target_agent = ? OR target_agent = 'all')"
            args.append(target_agent)
        if status:
            sql += " AND status = ?"
            args.append(status)
        if message_id:
            sql += " AND message_id = ?"
            args.append(message_id)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        args.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._row_to_delivery(r) for r in rows]

    # ── Memory & Changelog ──────────────────────────────────────────────────

    def set_memory(
        self,
        *,
        key: str,
        value: str,
        category: str = "decision",
        author: str = "system",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        k = key.strip()
        if not k:
            raise ValueError("key is required")
        now = _iso()
        tags_json = json.dumps(tags or [])
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO memory_entries (mem_key, value, category, author, tags, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(mem_key) DO UPDATE SET
                    value = excluded.value,
                    category = excluded.category,
                    author = excluded.author,
                    tags = excluded.tags,
                    updated_at = excluded.updated_at
                """,
                (k, value, category, author, tags_json, now),
            )
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, 'memory.set', ?, '[]', '', ?)",
                (author, f"Updated memory [{category}] {k}", now),
            )
        self._sync_markdown_mirrors()
        return {"key": k, "value": value, "category": category, "author": author, "tags": tags or [], "updatedAt": now}

    def search_memory(self, *, query: str = "", category: str = "", limit: int = 50) -> list[dict[str, Any]]:
        q = f"%{query.strip().lower()}%"
        sql = "SELECT * FROM memory_entries WHERE (LOWER(mem_key) LIKE ? OR LOWER(value) LIKE ? OR LOWER(tags) LIKE ?)"
        args: list[Any] = [q, q, q]
        if category:
            sql += " AND category = ?"
            args.append(category)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [
            {
                "key": r["mem_key"],
                "value": r["value"],
                "category": r["category"],
                "author": r["author"],
                "tags": json.loads(r["tags"]),
                "updatedAt": r["updated_at"],
            }
            for r in rows
        ]

    def append_changelog(
        self,
        *,
        agent_id: str,
        action: str,
        summary: str,
        files: list[str] | None = None,
        task_id: str = "",
    ) -> dict[str, Any]:
        now = _iso()
        normed = [norm_path_pattern(f) for f in (files or []) if f.strip()]
        with self._write_tx() as conn:
            cur = conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (agent_id, action, summary, json.dumps(normed), task_id, now),
            )
            entry_id = cur.lastrowid
        self._sync_markdown_mirrors()
        return {
            "entryId": entry_id,
            "agentId": agent_id,
            "action": action,
            "summary": summary,
            "files": normed,
            "taskId": task_id,
            "createdAt": now,
        }

    def recent_changelog(self, *, limit: int = 30, agent_id: str = "") -> list[dict[str, Any]]:
        sql = "SELECT * FROM changelog"
        args: list[Any] = []
        if agent_id:
            sql += " WHERE agent_id = ?"
            args.append(agent_id)
        sql += " ORDER BY entry_id DESC LIMIT ?"
        args.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [
            {
                "entryId": r["entry_id"],
                "agentId": r["agent_id"],
                "action": r["action"],
                "summary": r["summary"],
                "files": json.loads(r["files"]),
                "taskId": r["task_id"],
                "createdAt": r["created_at"],
            }
            for r in rows
        ]

    # ── Checkpoints & Mid-Work Limit Handoffs ───────────────────────────────

    def _row_to_checkpoint(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "checkpointId": row["checkpoint_id"],
            "taskId": row["task_id"],
            "agentId": row["agent_id"],
            "progressPct": int(row["progress_pct"]),
            "completedSteps": json.loads(row["completed_steps"]),
            "remainingSteps": json.loads(row["remaining_steps"]),
            "currentFile": row["current_file"],
            "currentLocation": row["current_location"],
            "filesModified": json.loads(row["files_modified"]),
            "nextAction": row["next_action"],
            "verificationState": row["verification_state"],
            "workingBranch": row["working_branch"],
            "limitReason": row["limit_reason"],
            "notes": row["notes"],
            "createdAt": row["created_at"],
        }

    def _insert_checkpoint(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        agent_id: str,
        progress_pct: int,
        completed_steps: list[str],
        remaining_steps: list[str],
        current_file: str,
        current_location: str,
        files_modified: list[str],
        next_action: str,
        verification_state: str,
        working_branch: str,
        limit_reason: str,
        notes: str,
        now: str,
    ) -> dict[str, Any]:
        cid = f"CP-{uuid.uuid4().hex[:8]}"
        pct = max(0, min(100, int(progress_pct)))
        norm_files = [norm_path_pattern(f) for f in files_modified if f.strip()]
        norm_cur = norm_path_pattern(current_file) if current_file.strip() else ""
        conn.execute(
            """
            INSERT INTO task_checkpoints (
                checkpoint_id, task_id, agent_id, progress_pct, completed_steps, remaining_steps,
                current_file, current_location, files_modified, next_action, verification_state,
                working_branch, limit_reason, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                task_id,
                agent_id,
                pct,
                json.dumps(completed_steps),
                json.dumps(remaining_steps),
                norm_cur,
                current_location.strip(),
                json.dumps(norm_files),
                next_action.strip(),
                verification_state.strip(),
                working_branch.strip(),
                limit_reason.strip(),
                notes.strip(),
                now,
            ),
        )
        row = conn.execute("SELECT * FROM task_checkpoints WHERE checkpoint_id = ?", (cid,)).fetchone()
        return self._row_to_checkpoint(row)

    def save_checkpoint(
        self,
        *,
        task_id: str,
        agent_id: str,
        progress_pct: int = 0,
        completed_steps: list[str] | None = None,
        remaining_steps: list[str] | None = None,
        current_file: str = "",
        current_location: str = "",
        files_modified: list[str] | None = None,
        next_action: str = "",
        verification_state: str = "",
        working_branch: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        now = _iso()
        with self._write_tx() as conn:
            trow = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if trow is None:
                raise ValueError(f"Task not found: {task_id}")
            cp = self._insert_checkpoint(
                conn,
                task_id=task_id,
                agent_id=agent_id,
                progress_pct=progress_pct,
                completed_steps=list(completed_steps or []),
                remaining_steps=list(remaining_steps or []),
                current_file=current_file,
                current_location=current_location,
                files_modified=list(files_modified or []),
                next_action=next_action,
                verification_state=verification_state,
                working_branch=working_branch,
                limit_reason="",
                notes=notes,
                now=now,
            )
            conn.execute(
                "UPDATE agents SET working_on = ?, last_seen_at = ? WHERE agent_id = ?",
                (f"{trow['title']} ({cp['progressPct']}%)", now, agent_id),
            )
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, 'task.checkpoint', ?, ?, ?, ?)",
                (agent_id, f"Checkpoint ({cp['progressPct']}%) on '{trow['title']}': {cp['nextAction'] or 'in progress'}", json.dumps(cp["filesModified"]), task_id, now),
            )
        self._sync_markdown_mirrors()
        return cp

    def handoff_on_limit(
        self,
        *,
        task_id: str,
        from_agent: str,
        to_agent: str = "any",
        limit_reason: str = "rate_limit",
        progress_pct: int = 0,
        completed_steps: list[str] | None = None,
        remaining_steps: list[str] | None = None,
        current_file: str = "",
        current_location: str = "",
        files_modified: list[str] | None = None,
        next_action: str = "",
        verification_state: str = "",
        working_branch: str = "",
        notes: str = "",
        ttl_minutes: int = 45,
    ) -> dict[str, Any]:
        """Atomically checkpoint progress, transfer/release path locks, and ship an urgent resume bundle."""
        now_dt = _utc_now()
        now = _iso(now_dt)
        exp_s = _iso(now_dt + timedelta(minutes=max(1, ttl_minutes)))
        target = to_agent.strip() or "any"
        with self._write_tx() as conn:
            trow = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if trow is None:
                raise ValueError(f"Task not found: {task_id}")
            cp = self._insert_checkpoint(
                conn,
                task_id=task_id,
                agent_id=from_agent,
                progress_pct=progress_pct,
                completed_steps=list(completed_steps or []),
                remaining_steps=list(remaining_steps or []),
                current_file=current_file,
                current_location=current_location,
                files_modified=list(files_modified or []),
                next_action=next_action,
                verification_state=verification_state,
                working_branch=working_branch,
                limit_reason=limit_reason or "rate_limit",
                notes=notes,
                now=now,
            )

            # Put task in handoff_ready state so another agent can immediately claim & resume it
            assigned_val = "unassigned" if target in {"any", "unassigned", "all"} else target
            summary_line = f"Handoff at {cp['progressPct']}% due to {cp['limitReason']} -> {assigned_val}"
            conn.execute(
                """
                UPDATE tasks SET
                    status = 'handoff_ready',
                    assigned_to = ?,
                    claimed_by = '',
                    blocker = ?,
                    summary = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (assigned_val, cp["limitReason"], summary_line, now, task_id),
            )

            # Mark sender offline/rate_limited and clear active task
            agent_status = "rate_limited" if "limit" in cp["limitReason"] or "quota" in cp["limitReason"] else "offline"
            conn.execute(
                "UPDATE agents SET status = ?, current_task_id = '', working_on = '', last_seen_at = ? WHERE agent_id = ?",
                (agent_status, now, from_agent),
            )

            # Transfer exclusive locks directly to target agent if named, otherwise release them cleanly
            held_rows = conn.execute("SELECT * FROM path_claims WHERE agent_id = ?", (from_agent,)).fetchall()
            transferred_paths: list[str] = []
            if assigned_val != "unassigned":
                for hr in held_rows:
                    conn.execute(
                        "UPDATE path_claims SET agent_id = ?, claimed_at = ?, expires_at = ?, reason = ? WHERE claim_id = ?",
                        (assigned_val, now, exp_s, f"Transferred on {cp['limitReason']} from {from_agent}", hr["claim_id"]),
                    )
                    transferred_paths.append(hr["path_pattern"])
            else:
                conn.execute("DELETE FROM path_claims WHERE agent_id = ?", (from_agent,))

            recipient = "all" if assigned_val == "unassigned" else assigned_val
            msg_body = (
                f"Agent '{from_agent}' hit '{cp['limitReason']}' at {cp['progressPct']}% on task {task_id} ('{trow['title']}').\n"
                f"Current file: {cp['currentFile'] or '(none)'} {cp['currentLocation']}\n"
                f"Next action: {cp['nextAction'] or '(see remaining steps)'}\n"
                f"Remaining steps: {json.dumps(cp['remainingSteps'])}\n"
                f"Call task_resume(taskId='{task_id}', agentId='<your_id>') to pick up exactly where they stopped."
            )
            self._insert_message(
                conn,
                from_agent=from_agent,
                to_agent=recipient,
                subject=f"LIMIT HANDOFF ({cp['progressPct']}%): {trow['title']}",
                body=msg_body,
                task_id=task_id,
                priority="urgent",
                now=now,
            )
            conn.execute(
                "INSERT INTO changelog (agent_id, action, summary, files, task_id, created_at) VALUES (?, 'task.handoff_limit', ?, ?, ?, ?)",
                (from_agent, summary_line, json.dumps(cp["filesModified"]), task_id, now),
            )
            self._emit_event(
                conn,
                event_type="task.handoff_limit",
                task_id=task_id,
                from_agent=from_agent,
                to_agent=recipient,
                payload={
                    "title": trow["title"],
                    "progressPct": cp["progressPct"],
                    "limitReason": cp["limitReason"],
                    "nextAction": cp["nextAction"],
                },
                now=now,
            )
            updated_task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self._sync_markdown_mirrors()
        return {
            "task": self._row_to_task(updated_task),
            "checkpoint": cp,
            "transferredPaths": transferred_paths,
            "notified": recipient,
        }

    def list_checkpoints(self, *, task_id: str = "", limit: int = 30) -> list[dict[str, Any]]:
        sql = "SELECT * FROM task_checkpoints"
        args: list[Any] = []
        if task_id:
            sql += " WHERE task_id = ?"
            args.append(task_id)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._row_to_checkpoint(r) for r in rows]

    def resume_task(self, *, task_id: str, agent_id: str, ttl_minutes: int = 30) -> dict[str, Any]:
        """Claim a handed-off/open task, acquire its path locks if clear, and return the full resume package."""
        task = self.claim_task(task_id=task_id, agent_id=agent_id)
        checkpoints = self.list_checkpoints(task_id=task_id, limit=5)
        latest_cp = checkpoints[0] if checkpoints else None

        # Ensure path locks are active for the resuming agent (claim task paths + current file if not held)
        desired_paths = list(task["paths"])
        if latest_cp and latest_cp["currentFile"] and latest_cp["currentFile"] not in desired_paths:
            desired_paths.append(latest_cp["currentFile"])
        path_result: dict[str, Any] = {"granted": True, "claims": [], "conflicts": []}
        if desired_paths:
            path_result = self.claim_paths(
                agent_id=agent_id,
                paths=desired_paths,
                mode="exclusive",
                ttl_minutes=ttl_minutes,
                reason=f"Resumed task {task_id}",
            )

        if latest_cp:
            resume_prompt = (
                f"RESUMING TASK {task['taskId']}: {task['title']}\n"
                f"Prior agent '{latest_cp['agentId']}' stopped at {latest_cp['progressPct']}% ({latest_cp['limitReason'] or 'checkpoint'}).\n"
                f"Completed steps: {latest_cp['completedSteps']}\n"
                f"Remaining steps: {latest_cp['remainingSteps']}\n"
                f"Current file/location: {latest_cp['currentFile']} {latest_cp['currentLocation']}\n"
                f"Files already modified: {latest_cp['filesModified']}\n"
                f"Verification state: {latest_cp['verificationState']}\n"
                f"Exact next action: {latest_cp['nextAction']}\n"
                f"Notes: {latest_cp['notes']}"
            )
        else:
            resume_prompt = f"RESUMING TASK {task['taskId']}: {task['title']}\nDescription: {task['description']}"

        return {
            "task": task,
            "checkpoint": latest_cp,
            "pathLocks": path_result,
            "resumePrompt": resume_prompt,
            "sharedMemory": self.search_memory(limit=25),
            "recentChangelog": self.recent_changelog(limit=15),
        }

    # ── Auto-Ping Watchers, Triggers & Live Event Stream ─────────────────────

    def watch_task(self, *, task_id: str, agent_id: str) -> dict[str, Any]:
        now = _iso()
        with self._write_tx() as conn:
            trow = conn.execute("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if trow is None:
                raise ValueError(f"Task not found: {task_id}")
            conn.execute(
                "INSERT OR IGNORE INTO task_watchers (task_id, agent_id, created_at) VALUES (?, ?, ?)",
                (task_id, agent_id.strip(), now),
            )
            rows = conn.execute("SELECT agent_id FROM task_watchers WHERE task_id = ? ORDER BY agent_id", (task_id,)).fetchall()
        return {"taskId": task_id, "watchers": [r["agent_id"] for r in rows]}

    def register_trigger(
        self,
        *,
        agent_id: str,
        webhook_url: str = "",
        cli_cmd: str = "",
        events: list[str] | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        aid = agent_id.strip()
        if not aid:
            raise ValueError("agent_id is required")
        if not webhook_url.strip() and not cli_cmd.strip():
            raise ValueError("Provide either webhook_url or cli_cmd")
        ev_list = list(events or ["task.done", "task.in_review", "task.blocked", "task.handoff_limit", "message.sent"])
        now = _iso()
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO agent_triggers (agent_id, webhook_url, cli_cmd, events, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    webhook_url = excluded.webhook_url,
                    cli_cmd = excluded.cli_cmd,
                    events = excluded.events,
                    enabled = excluded.enabled,
                    created_at = excluded.created_at
                """,
                (aid, webhook_url.strip(), cli_cmd.strip(), json.dumps(ev_list), 1 if enabled else 0, now),
            )
        return {
            "agentId": aid,
            "webhookUrl": webhook_url.strip(),
            "cliCmd": cli_cmd.strip(),
            "events": ev_list,
            "enabled": enabled,
            "createdAt": now,
        }

    def list_triggers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM agent_triggers ORDER BY created_at DESC").fetchall()
        return [
            {
                "agentId": r["agent_id"],
                "webhookUrl": r["webhook_url"],
                "cliCmd": r["cli_cmd"],
                "events": json.loads(r["events"]),
                "enabled": bool(r["enabled"]),
                "createdAt": r["created_at"],
            }
            for r in rows
        ]

    def get_events_since(self, *, since_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bus_events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(since_seq), max(1, limit)),
            ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "eventType": r["event_type"],
                "taskId": r["task_id"],
                "fromAgent": r["from_agent"],
                "toAgent": r["to_agent"],
                "payload": json.loads(r["payload"]),
                "createdAt": r["created_at"],
            }
            for r in rows
        ]

    def latest_event_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM bus_events").fetchone()
        return int(row["max_seq"]) if row else 0

    def await_events(
        self,
        *,
        agent_id: str,
        task_id: str = "",
        timeout_seconds: float = 30.0,
        target_statuses: list[str] | None = None,
    ) -> dict[str, Any]:
        """Block cleanly until an auto-ping/message arrives or watched task reaches target status."""
        targets = set(target_statuses or ["done", "in_review", "handoff_ready", "blocked", "cancelled"])
        deadline = time.monotonic() + max(0.2, min(300.0, float(timeout_seconds)))
        while True:
            inbox = self.read_inbox(agent_id=agent_id, unread_only=True, limit=30)
            if task_id:
                matching = [m for m in inbox if m.get("taskId") == task_id]
                tasks = self.list_tasks(limit=200)
                watched = next((t for t in tasks if t.get("taskId") == task_id), None)
                if matching or (watched and watched.get("status") in targets):
                    return {"woken": True, "event": "task_update_or_ping", "task": watched, "messages": matching or inbox}
            elif inbox:
                return {"woken": True, "event": "inbox_ping", "messages": inbox}

            rem = deadline - time.monotonic()
            if rem <= 0:
                return {"woken": False, "event": "timeout", "messages": []}
            with self._event_cv:
                self._event_cv.wait(timeout=min(0.4, rem))

    # ── Briefing & Snapshot ─────────────────────────────────────────────────

    def repo_briefing(self, *, agent_id: str = "") -> dict[str, Any]:
        with self._write_tx() as conn:
            self._purge_expired_claims(conn)
            claims = conn.execute("SELECT * FROM path_claims ORDER BY expires_at ASC").fetchall()
        agents = self.list_agents()
        open_tasks = [t for t in self.list_tasks(limit=200) if t["status"] not in {"done", "cancelled"}]
        inbox = self.read_inbox(agent_id=agent_id, unread_only=True, limit=30) if agent_id else []
        memory = self.search_memory(limit=25)
        recent = self.recent_changelog(limit=20)
        checkpoints = self.list_checkpoints(limit=15)
        return {
            "repo": str(self.repo_dir),
            "agents": agents,
            "pathClaims": [
                {
                    "claimId": c["claim_id"],
                    "agentId": c["agent_id"],
                    "pathPattern": c["path_pattern"],
                    "mode": c["mode"],
                    "reason": c["reason"],
                    "expiresAt": c["expires_at"],
                }
                for c in claims
            ],
            "activeTasks": open_tasks,
            "myUnreadInbox": inbox,
            "latestCheckpoints": checkpoints,
            "sharedMemory": memory,
            "recentChangelog": recent,
        }

    def snapshot(self, *, changelog_limit: int = 50, message_limit: int = 50) -> dict[str, Any]:
        with self._write_tx() as conn:
            self._purge_expired_claims(conn)
            claims = conn.execute("SELECT * FROM path_claims ORDER BY claimed_at DESC").fetchall()
            msgs = conn.execute("SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (message_limit,)).fetchall()
            w_rows = conn.execute("SELECT task_id, agent_id FROM task_watchers ORDER BY task_id, agent_id").fetchall()
        watchers_map: dict[str, list[str]] = {}
        for wr in w_rows:
            watchers_map.setdefault(wr["task_id"], []).append(wr["agent_id"])
        return {
            "repo": str(self.repo_dir),
            "repoName": self.repo_dir.name,
            "generatedAt": _iso(),
            "agents": self.list_agents(),
            "tasks": self.list_tasks(limit=200),
            "pathClaims": [
                {
                    "claimId": c["claim_id"],
                    "agentId": c["agent_id"],
                    "pathPattern": c["path_pattern"],
                    "mode": c["mode"],
                    "reason": c["reason"],
                    "claimedAt": c["claimed_at"],
                    "expiresAt": c["expires_at"],
                }
                for c in claims
            ],
            "messages": [
                {
                    "messageId": m["message_id"],
                    "fromAgent": m["from_agent"],
                    "toAgent": m["to_agent"],
                    "subject": m["subject"],
                    "body": m["body"],
                    "taskId": m["task_id"],
                    "priority": m["priority"],
                    "createdAt": m["created_at"],
                }
                for m in msgs
            ],
            "watchers": watchers_map,
            "triggers": self.list_triggers(),
            "deliveries": self.list_deliveries(limit=100),
            "events": self.get_events_since(since_seq=max(0, self.latest_event_seq() - 30), limit=30),
            "checkpoints": self.list_checkpoints(limit=30),
            "memory": self.search_memory(limit=100),
            "changelog": self.recent_changelog(limit=changelog_limit),
        }
