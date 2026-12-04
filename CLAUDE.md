# Agent Manager — notes for coding agents

Read `docs/SPEC.md` (scope, roadmap) and `docs/DATA_SOURCES.md` (every usage source and why)
before changing behaviour. This file holds what those don't: how to work here and current state.

## Dev loop (Windows, PowerShell)

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"   # never install outside the venv
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check src tests; .\.venv\Scripts\ruff.exe format src tests
.\.venv\Scripts\agm.exe doctor      # live check of every data source on this machine
```

CI (`.github/workflows/ci.yml`) runs ruff + pytest on Windows/macOS/Linux, Python 3.10 and 3.13.
Commit only when tests and ruff pass. Push to `main` is fine for now (solo repo).

## Layout

- `src/agent_manager/providers/` — one collector per agent; each returns `ProviderUsage` with a
  quality label (exact / estimated / manual / unknown) and must never raise.
- `planner.py` — deterministic planner (no LLM). Units are fractions of a provider's budget window.
- `service.py` — shared ops for CLI, MCP and dashboard. `cli.py` (typer), `mcp_server.py`,
  `dashboard.py` + `web/index.html`, `integrations.py` (Claude hook, repo linking, scheduler).
- User data lives in `~/.agent-manager/` (override with `AGM_HOME`); tests isolate it.

## Hard rules

- Never use subscription OAuth tokens against vendor cloud endpoints (Claude OAuth probe stays
  opt-in; never call Google Cloud Code with Antigravity's login). Local, read-only sources and the
  vendors' own CLIs only. See DATA_SOURCES.md.
- `rich` console output treats `[...]` as markup: print literal brackets with plain `print()` or
  `rich.markup.escape`.
- Add a test for every parser change, with a sample payload.

## State (verified on the owner's Windows laptop, 2026-12-03)

- Claude: exact via status line hook. Codex: exact via `codex app-server` (owner doesn't use
  Codex; may be disabled in config). Antigravity desktop 2.35.2: exact via local language server,
  token from `~/.gemini/antigravity/daemon/hub_<port>.json`.
- Daily schedule installed from XML (runs on battery, catches up after a missed start).

## Open items

1. Confirm Antigravity weekly buckets appear in `agm usage` (`weekly:...` rows) after commit
   9c646df; the local `RetrieveUserQuotaSummary` method name is unverified. Fallback is
   `agy /usage`, whose JSON shape is also unverified — capture real output into a test fixture.
2. Roadmap in docs/SPEC.md (team mode, API routing proxy, more agents, tray app).
