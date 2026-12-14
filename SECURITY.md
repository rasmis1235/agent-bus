# Security Policy

## Security Model

- `agent-bus serve` refuses non-loopback bindings (`127.0.0.1`, `localhost`, `::1` only).
- Mutating HTTP endpoints (`/mcp`, `/api/tool/*`, `/api/snapshot`) require a per-session Bearer token unless `--no-auth` is explicitly passed for isolated local tests.
- Ephemeral runtime state (`.agentbus/bus.db*`, `.agentbus/daemon.json`) should stay gitignored.

## Reporting a Vulnerability

Report security issues privately via GitHub **Security -> Advisories -> Report a vulnerability**.
