"""Zero-dependency live Mission Control Web Dashboard HTML generator for AgentBus."""

from __future__ import annotations

import json


def render_dashboard_html(session_token: str) -> str:
    """Render the self-contained live web UI with embedded session token for same-origin API calls."""
    token_js = json.dumps(session_token)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AgentBus — Live Multi-Agent Mediator</title>
<style>
  :root {{
    --bg: #0b1020;
    --panel: #121933;
    --panel2: #182143;
    --border: #283566;
    --text: #e6ecff;
    --muted: #93a3cf;
    --accent: #6366f1;
    --cyan: #22d3ee;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 14px 20px;
    border-bottom: 1px solid var(--border);
    background: #0d1429;
  }}
  .brand {{ font-weight: 700; font-size: 18px; display: flex; align-items: center; gap: 10px; }}
  .pill {{
    background: var(--panel2);
    border: 1px solid var(--border);
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    color: var(--cyan);
  }}
  main {{
    padding: 16px 20px 32px;
    display: grid;
    gap: 16px;
    grid-template-columns: repeat(12, 1fr);
  }}
  .card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
    overflow: hidden;
  }}
  .span-4 {{ grid-column: span 4; }}
  .span-8 {{ grid-column: span 8; }}
  .span-6 {{ grid-column: span 6; }}
  .span-12 {{ grid-column: span 12; }}
  @media (max-width: 1024px) {{
    .span-4, .span-8, .span-6 {{ grid-column: span 12; }}
  }}
  h2 {{
    margin: 0 0 10px;
    font-size: 14px;
    text-transform: uppercase;
    letter-spacing: .06em;
    color: var(--muted);
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .list {{ display: flex; flex-direction: column; gap: 8px; max-height: 360px; overflow-y: auto; }}
  .item {{
    background: var(--panel2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 9px 11px;
    font-size: 13px;
  }}
  .row {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }}
  .badge {{
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 6px;
    background: #1f2a52;
    color: #cbd5f5;
  }}
  .status-working {{ color: var(--amber); }}
  .status-online {{ color: var(--green); }}
  .status-blocked {{ color: var(--red); }}
  .status-rate_limited {{ color: var(--red); }}
  .status-stale {{ color: var(--muted); }}
  .kanban {{
    display: grid;
    grid-template-columns: repeat(6, minmax(170px, 1fr));
    gap: 10px;
    overflow-x: auto;
  }}
  .col {{
    background: #0e152b;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px;
    min-height: 220px;
  }}
  .col-title {{ font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 8px; text-transform: uppercase; }}
  .form-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 8px; }}
  input, select, textarea, button {{
    background: #0d1327;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 7px 9px;
    font-size: 13px;
  }}
  button {{
    background: var(--accent);
    border-color: var(--accent);
    font-weight: 600;
    cursor: pointer;
  }}
  button.secondary {{ background: var(--panel2); border-color: var(--border); }}
  button.mini {{ padding: 3px 7px; font-size: 11px; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--cyan); }}
  .muted {{ color: var(--muted); font-size: 12px; }}
  #toast-wrap {{
    position: fixed;
    right: 18px;
    bottom: 18px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    z-index: 9999;
    max-width: 360px;
  }}
  .toast {{
    background: #162147;
    border: 1px solid var(--cyan);
    border-radius: 9px;
    padding: 10px 13px;
    font-size: 13px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, .45);
  }}
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>AgentBus</span>
    <span class="pill" id="repo-name">Loading...</span>
    <span class="pill" id="agent-count">0 agents</span>
    <span class="pill" id="sse-pill">Connecting SSE...</span>
  </div>
  <div class="row">
    <span class="muted" id="last-sync">Syncing...</span>
    <button class="secondary mini" id="sound-btn" onclick="toggleSound()">Sound: On</button>
    <button class="secondary mini" onclick="refreshSnapshot()">Refresh Now</button>
  </div>
</header>
<div id="toast-wrap"></div>

<main>
  <section class="card span-4">
    <h2>Active Agents & Accounts</h2>
    <div class="list" id="agents-list"></div>
  </section>

  <section class="card span-4">
    <h2>Workspace Path Locks</h2>
    <div class="list" id="claims-list"></div>
  </section>

  <section class="card span-4">
    <h2>Human Coordinator Dispatch</h2>
    <div class="form-grid">
      <input id="task-title" placeholder="Task title..." />
      <input id="task-assignee" placeholder="Assign to (agentId or unassigned)" />
    </div>
    <div class="form-grid">
      <input id="task-paths" placeholder="Paths (comma-sep: src/auth/**)" />
      <select id="task-prio">
        <option value="medium">Priority: medium</option>
        <option value="high">Priority: high</option>
        <option value="urgent">Priority: urgent</option>
        <option value="low">Priority: low</option>
      </select>
    </div>
    <button onclick="createTask()">+ Assign Task</button>
    <hr style="border-color: var(--border); margin: 12px 0;" />
    <div class="form-grid">
      <input id="msg-to" placeholder="To agentId (or all)" value="all" />
      <input id="msg-body" placeholder="Message / directive..." />
    </div>
    <button class="secondary" onclick="sendMsg()">Send Cross-Agent Message</button>
  </section>

  <section class="card span-12">
    <h2>Live Task Board</h2>
    <div class="kanban" id="kanban-board"></div>
  </section>

  <section class="card span-6">
    <h2>Cross-Agent Messages</h2>
    <div class="list" id="messages-list"></div>
  </section>

  <section class="card span-6">
    <h2>Shared Memory & Changelog</h2>
    <div class="list" id="changelog-list"></div>
  </section>

  <section class="card span-12">
    <h2>Universal Connect (Any AI Agent / IDE / Laptop Service)</h2>
    <div class="row" style="flex-wrap:wrap;gap:10px;">
      <div>
        <div class="muted">MCP Streamable HTTP: <span class="mono" id="u-mcp-url"></span> · Guide: <span class="mono" id="u-guide-url"></span></div>
        <div class="muted" style="margin-top:4px;">Paste this into ANY AI agent (Cursor, Windsurf, Gemini, Claude, Codex, Copilot, CLI):</div>
      </div>
      <button class="mini secondary" onclick="copyUniversalPrompt()">Copy Universal AI Prompt</button>
    </div>
    <pre class="mono" id="u-prompt-box" style="margin:8px 0 0;white-space:pre-wrap;background:#0d1327;padding:8px;border-radius:6px;border:1px solid var(--border);"></pre>
  </section>
</main>

<script>
const TOKEN = {token_js};

async function api(path, body = null) {{
  const opts = {{
    method: body ? "POST" : "GET",
    headers: {{
      "Content-Type": "application/json",
      ...(TOKEN ? {{ "Authorization": "Bearer " + TOKEN }} : {{}})
    }},
    ...(body ? {{ body: JSON.stringify(body) }} : {{}})
  }};
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.ok === false) throw new Error(data.error || "Request failed");
  return data;
}}

function esc(s) {{
  return String(s ?? "").replace(/[&<>"]/g, c => ({{ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;" }}[c]));
}}

async function refreshSnapshot() {{
  try {{
    const snap = await api("/api/snapshot");
    document.getElementById("repo-name").textContent = snap.repoName || snap.repo;
    document.getElementById("agent-count").textContent = `${{snap.agents.length}} agents`;
    document.getElementById("last-sync").textContent = `Updated ${{snap.generatedAt}}`;
    updateConnectBox(snap.repo || snap.repoName);

    const agEl = document.getElementById("agents-list");
    agEl.innerHTML = snap.agents.length ? snap.agents.map(a => `
      <div class="item">
        <div class="row">
          <strong>${{esc(a.agentId)}}</strong>
          <span class="badge">${{esc(a.client)}}${{a.accountLabel ? " · " + esc(a.accountLabel) : ""}}</span>
        </div>
        <div class="row" style="margin-top:4px;">
          <span class="status-${{esc(a.status)}}">● ${{esc(a.status)}}</span>
          <span class="mono">${{esc(a.branch || "")}}</span>
        </div>
        ${{a.workingOn ? `<div class="muted" style="margin-top:4px;">Working on: ${{esc(a.workingOn)}}</div>` : ""}}
      </div>
    `).join("") : '<div class="muted">No agents registered yet.</div>';

    const clEl = document.getElementById("claims-list");
    clEl.innerHTML = snap.pathClaims.length ? snap.pathClaims.map(c => `
      <div class="item">
        <div class="row">
          <span class="mono">${{esc(c.pathPattern)}}</span>
          <span class="badge">${{esc(c.mode)}}</span>
        </div>
        <div class="muted" style="margin-top:4px;">Held by <strong>${{esc(c.agentId)}}</strong> · expires ${{esc(c.expiresAt)}}</div>
      </div>
    `).join("") : '<div class="muted">No active path locks.</div>';

    const statuses = ["open", "in_progress", "handoff_ready", "in_review", "blocked", "done"];
    const kb = document.getElementById("kanban-board");
    kb.innerHTML = statuses.map(st => {{
      const items = snap.tasks.filter(t => t.status === st);
      return `<div class="col">
        <div class="col-title">${{st.replace("_", " ")}} (${{items.length}})</div>
        ${{items.map(t => `
          <div class="item" style="margin-bottom:8px;">
            <div class="row">
              <span class="mono">${{esc(t.taskId)}}</span>
              <span class="badge">${{esc(t.priority)}}</span>
            </div>
            <div style="font-weight:600;margin:4px 0;">${{esc(t.title)}}</div>
            <div class="muted">Owner: ${{esc(t.claimedBy || t.assignedTo)}}</div>
            ${{t.summary ? `<div class="muted" style="margin-top:3px;">${{esc(t.summary)}}</div>` : ""}}
            ${{t.paths && t.paths.length ? `<div class="mono" style="margin-top:3px;">${{esc(t.paths.join(", "))}}</div>` : ""}}
            ${{st !== "done" ? `<div class="row" style="margin-top:6px;">
              <button class="mini secondary" onclick="markDone('${{esc(t.taskId)}}')">Done</button>
              ${{st === "in_progress" ? `<button class="mini secondary" onclick="handoffTask('${{esc(t.taskId)}}', '${{esc(t.claimedBy || t.assignedTo)}}')">Handoff</button>` : ""}}
            </div>` : ""}}
          </div>
        `).join("")}}
      </div>`;
    }}).join("");

    const delivByMsg = {{}};
    (snap.deliveries || []).forEach(d => {{
      if (!delivByMsg[d.messageId]) delivByMsg[d.messageId] = [];
      delivByMsg[d.messageId].push(d);
    }});

    const mEl = document.getElementById("messages-list");
    mEl.innerHTML = snap.messages.length ? snap.messages.map(m => {{
      const dels = delivByMsg[m.messageId] || [];
      const delHtml = dels.map(d => {{
        const stColor = d.status === "acked" ? "var(--green)" : (d.status === "delivered" ? "var(--cyan)" : (d.status === "failed" ? "var(--red)" : "var(--amber)"));
        return `<span class="badge" style="border-color:${{stColor}};color:${{stColor}};">${{esc(d.targetAgent)}}: ${{esc(d.status)}} (${{esc(d.channel)}} #${{d.attemptCount}})</span>`;
      }}).join(" ");
      return `
      <div class="item">
        <div class="row">
          <strong>${{esc(m.fromAgent)}} -> ${{esc(m.toAgent)}}</strong>
          <span class="muted">${{esc(m.createdAt)}}</span>
        </div>
        ${{m.subject ? `<div style="font-weight:600;margin-top:3px;">${{esc(m.subject)}}</div>` : ""}}
        <div style="margin-top:3px;">${{esc(m.body)}}</div>
        <div class="row" style="margin-top:6px;flex-wrap:wrap;gap:6px;">
          <div>${{delHtml || '<span class="badge">bus</span>'}}</div>
          <button class="mini secondary" onclick="ackMsg('${{esc(m.messageId)}}', '${{esc(m.toAgent)}}')">Ack</button>
        </div>
      </div>`;
    }}).join("") : '<div class="muted">No cross-agent messages yet.</div>';

    const logEl = document.getElementById("changelog-list");
    const cpHtml = (snap.checkpoints || []).slice(0, 6).map(cp => `
      <div class="item" style="border-color: var(--amber);">
        <div class="row">
          <span class="mono">CHECKPOINT ${{esc(cp.taskId)}} · ${{cp.progressPct}}%</span>
          <span class="badge">${{esc(cp.limitReason || "saved")}} · by ${{esc(cp.agentId)}}</span>
        </div>
        ${{cp.currentFile ? `<div class="mono" style="margin-top:3px;">At: ${{esc(cp.currentFile)}} ${{esc(cp.currentLocation)}}</div>` : ""}}
        ${{cp.nextAction ? `<div style="margin-top:3px;">Next: ${{esc(cp.nextAction)}}</div>` : ""}}
      </div>
    `).join("");
    const memHtml = snap.memory.slice(0, 8).map(mem => `
      <div class="item">
        <div class="row">
          <span class="mono">[${{esc(mem.category)}}] ${{esc(mem.key)}}</span>
          <span class="muted">by ${{esc(mem.author)}}</span>
        </div>
        <div style="margin-top:3px;">${{esc(mem.value)}}</div>
      </div>
    `).join("");
    const chHtml = snap.changelog.slice(0, 20).map(ev => `
      <div class="item">
        <div class="row">
          <strong>${{esc(ev.agentId)}} · ${{esc(ev.action)}}</strong>
          <span class="muted">${{esc(ev.createdAt)}}</span>
        </div>
        <div style="margin-top:3px;">${{esc(ev.summary)}}</div>
      </div>
    `).join("");
    logEl.innerHTML = (cpHtml + memHtml + chHtml) || '<div class="muted">No memory or changelog entries yet.</div>';
  }} catch (err) {{
    document.getElementById("last-sync").textContent = "Error: " + err.message;
  }}
}}

async function createTask() {{
  const title = document.getElementById("task-title").value.trim();
  if (!title) return;
  const assignedTo = document.getElementById("task-assignee").value.trim() || "unassigned";
  const pathsRaw = document.getElementById("task-paths").value.trim();
  const paths = pathsRaw ? pathsRaw.split(",").map(s => s.trim()).filter(Boolean) : [];
  const priority = document.getElementById("task-prio").value;
  await api("/api/tool/task_create", {{ title, createdBy: "human", assignedTo, paths, priority }});
  document.getElementById("task-title").value = "";
  document.getElementById("task-paths").value = "";
  refreshSnapshot();
}}

async function markDone(taskId) {{
  await api("/api/tool/task_update", {{ taskId, agentId: "human", status: "done", releaseClaims: true }});
  refreshSnapshot();
}}

async function handoffTask(taskId, fromAgent) {{
  const toAgent = window.prompt("Hand off task " + taskId + " to which agentId? (leave 'any' for open pool)", "any");
  if (toAgent === null) return;
  const note = window.prompt("Optional next-action / handoff note:", "Continue where previous agent stopped.");
  await api("/api/tool/task_handoff_on_limit", {{
    taskId,
    fromAgent: fromAgent || "unknown",
    toAgent: (toAgent || "any").trim(),
    limitReason: "manual_handoff",
    nextAction: (note || "").trim()
  }});
  refreshSnapshot();
}}

async function sendMsg() {{
  const toAgent = document.getElementById("msg-to").value.trim() || "all";
  const body = document.getElementById("msg-body").value.trim();
  if (!body) return;
  await api("/api/tool/message_send", {{ fromAgent: "human", toAgent, body }});
  document.getElementById("msg-body").value = "";
  refreshSnapshot();
}}

async function ackMsg(messageId, toAgent) {{
  const agentId = (toAgent && toAgent !== "all") ? toAgent : "human";
  await api("/api/tool/delivery_ack", {{ agentId, messageId }});
  refreshSnapshot();
}}

function copyUniversalPrompt() {{
  const txt = document.getElementById("u-prompt-box").textContent || "";
  if (navigator.clipboard && txt) navigator.clipboard.writeText(txt).catch(() => {{}});
  showToast("Copied Universal Prompt", "Paste into any AI agent to onboard automatically.");
}}

function updateConnectBox(repo) {{
  const base = window.location.origin;
  document.getElementById("u-mcp-url").textContent = base + "/mcp";
  document.getElementById("u-guide-url").textContent = base + "/guide";
  document.getElementById("u-prompt-box").textContent =
    `Connect to AgentBus for "${{repo}}" via agent-bus MCP (or ${{base}}/guide) and call agent_onboard(client="<your-name>", workingOn="<task>") first to register and read live instructions.`;
}}

let soundOn = true;

function toggleSound() {{
  soundOn = !soundOn;
  document.getElementById("sound-btn").textContent = "Sound: " + (soundOn ? "On" : "Off");
}}

function playPing() {{
  if (!soundOn || !window.AudioContext) return;
  try {{
    const ctx = new AudioContext();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(740, ctx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(1046, ctx.currentTime + 0.09);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.22);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.22);
  }} catch (_e) {{}}
}}

function showToast(title, detail) {{
  const wrap = document.getElementById("toast-wrap");
  const el = document.createElement("div");
  el.className = "toast";
  el.innerHTML = `<div style="font-weight:700;color:var(--cyan);margin-bottom:3px;">${{esc(title)}}</div><div class="muted" style="color:var(--text);">${{esc(detail)}}</div>`;
  wrap.prepend(el);
  setTimeout(() => el.remove(), 7000);
}}

function startEventStream() {{
  const url = "/api/events" + (TOKEN ? "?token=" + encodeURIComponent(TOKEN) : "");
  const es = new EventSource(url);
  es.addEventListener("ready", () => {{
    document.getElementById("sse-pill").textContent = "Live Auto-Ping ●";
  }});
  ["ping.visible", "delivery.delivered", "delivery.retry_scheduled", "delivery.failed", "delivery.acked", "task.done", "task.in_review", "task.blocked", "task.handoff_limit", "task.handoff_ready", "task.created", "task.delegated", "message.sent"].forEach(evName => {{
    es.addEventListener(evName, (e) => {{
      try {{
        const data = JSON.parse(e.data);
        const p = data.payload || {{}};
        const detail = p.title || p.subject || p.body || p.snippet || ("from " + (data.fromAgent || "agent"));
        showToast("AUTO-PING · " + evName, `${{data.taskId ? data.taskId + ": " : ""}}${{detail}}`);
        if (evName !== "task.created" && evName !== "delivery.acked") playPing();
      }} catch (_err) {{}}
      refreshSnapshot();
    }});
  }});
  es.onerror = () => {{
    document.getElementById("sse-pill").textContent = "SSE Reconnecting...";
  }};
}}

refreshSnapshot();
startEventStream();
setInterval(refreshSnapshot, 5000);
</script>
</body>
</html>
"""
