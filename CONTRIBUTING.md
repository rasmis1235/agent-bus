# Contributing to AgentBus

Thank you for helping improve **AgentBus**!

## Development & Tests

```bash
python -m unittest discover -s tests -v
```

## Guidelines

- Keep `agent-bus` **zero external runtime dependencies** (Python 3.10+ stdlib only).
- Ensure SQLite write operations use explicit `BEGIN IMMEDIATE` transactions in `src/agent_bus/store.py`.
- Keep all HTTP services bound strictly to loopback (`127.0.0.1` / `localhost` / `::1`).
- Add unit/integration tests for every new MCP tool, path overlap rule, or CLI command.
