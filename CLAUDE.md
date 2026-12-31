# Agent Manager — notes for coding agents

Start with `docs/PROGRESS.md` (what is done, what is next, how to hand over) and update it with every
change. Read `docs/SPEC.md` (scope, roadmap) and `docs/DATA_SOURCES.md` (every usage source and why)
before changing behaviour. This file holds what those don't: how to work here and current state.

## Dev loop (Windows, PowerShell)

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,app]"   # never install outside the venv
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check src tests; .\.venv\Scripts\ruff.exe format src tests
.\.venv\Scripts\agm.exe doctor      # live check of every data source on this machine
```

Reinstalling while Claude Code's `agent-manager` MCP server runs fails with WinError 32 on
`.venv\Scripts\agm.exe` (the launcher is locked). The package itself still installs; delete the
leftover `.venv\Lib\site-packages\~gent_manager-*.dist-info` and run `pip check`. Code changes
need no reinstall (editable install); only dependency changes do.

CI (`.github/workflows/ci.yml`) runs ruff + pytest on Windows/macOS/Linux, Python 3.10 and 3.13.
Commit only when tests and ruff pass. Push to `main` is fine for now (solo repo).

## Layout

- `src/agent_manager/providers/` — one collector per agent; each returns `ProviderUsage` with a
  quality label (exact / estimated / manual / unknown) and must never raise.
- `planner.py` — deterministic planner (no LLM). Units are fractions of a provider's budget window.
- `service.py` — shared ops for CLI, MCP and dashboard. Read plans through `current_plan()` only. `cli.py` (typer), `mcp_server.py`,
  `dashboard.py` + `web/` (the app's screens: `app.js`, `app.css`), `integrations.py` (Claude hook, repo linking, scheduler),
  `measure.py` (what a task cost), `alerts.py` (desktop notifications).
- `agents.py` (agents people add: definitions, commands, sharing), `providers/custom.py` (their usage).
  Ask "can it be started?" with `agents.can()`, never by comparing names.
- `desktop.py` (window, tray), `appstate.py` (what the app remembers and can do), `settings.py` (config
  edits that keep comments), `review.py`, `sessions.py` (which Claude sessions wait for the user), `providers/help.py` (what to do without a reading).
- `packaging/` + `.github/workflows/app.yml`: the Windows installer and its install/update/uninstall test.
- User data lives in `~/.agent-manager/` (override with `AGM_HOME`); tests isolate it.

## Hard rules

- Never use subscription OAuth tokens against vendor cloud endpoints (Claude OAuth probe stays
  opt-in; never call Google Cloud Code with Antigravity's login). Local, read-only sources and the
  vendors' own CLIs only. See DATA_SOURCES.md.
- Only the user may set an added agent's commands. No MCP tool may write `open`, `ask` or `usage`.
- `rich` console output treats `[...]` as markup: print literal brackets with plain `print()` or
  `rich.markup.escape`.
- Tests must never reach the real home: use the fixtures in `conftest.py`, and `monkeypatch.context()`
  rather than `monkeypatch.undo()`.
- Add a test for every parser change, with a sample payload.

## State (verified on the owner's Windows laptop, 2026-12-04)

- All three agents read **exact with their apps closed**: Claude via `claude -p /usage`
  (status line hook when a session is open), Codex via `codex app-server`, Antigravity via
  `agy -p /usage` (local language server + `hub_<port>.json` token when the app is open).
  Owner doesn't use Codex; it may be disabled in config.
- Real payloads for every Antigravity and Claude CLI parser are in `tests/fixtures/`.
- Daily schedule installed from XML (runs on battery, catches up after a missed start).
- Tests never run real vendor CLIs: `conftest.py` sets `AGM_DISABLE_CLI_PROBES=1`.

## Open items

1. Reliability work in progress: `docs/PROGRESS.md`.
2. Ideas and research not built yet: `docs/IDEAS.md`. Read it before starting new features.
3. Roadmap in docs/SPEC.md (team mode, API routing proxy, more agents, tray app).
