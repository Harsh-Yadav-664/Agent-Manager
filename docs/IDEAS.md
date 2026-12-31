# Ideas and research

Living list of ideas, what was found when we looked into them, and what is still open.
Nothing here is promised; keep entries even when research says "no" so the reasoning isn't lost.
Status: **done** · **partly** · **open** · **parked** (looked into, not worth it now).

---

## 1. Accurate usage with every app closed — **done** (2026-12-04)

Goal: never depend on Claude Code, Codex or Antigravity being open.

Finding: each vendor ships an official CLI whose `/usage` (or equivalent) is a *local command*:
no model call, 0 tokens, and it works with the desktop app closed.

| Agent | Command | Time | Notes |
|---|---|---|---|
| Claude | `claude -p /usage --output-format json` | ~6 s | `"local_command": "usage"`; text lines for session (5h) and week, per-model weeks when the plan has them |
| Codex | `codex app-server` → `account/rateLimits/read` | ~2 s | already used since v0.1 |
| Antigravity | `agy --output-format json -p /usage` | ~12 s | same group/bucket shape as the app's `RetrieveUserQuotaSummary`, snake_case |

Order now: live app sources when they are fresh (status line, language server) → vendor CLI →
last good reading → manual. `use_cli: false` per provider turns the CLI probe off.

Still open:
- **Speed**: the CLI probes take 6–12 s. Cache for N minutes per provider (the collector already
  reuses a fresh plan) and refresh in the background from the dashboard.
- **claude.ai chat usage** shares the same pool. `/usage` shows the server's account-wide
  figure (it matched the status line exactly), so chat should be included — confirm by chatting
  on claude.ai and re-reading. Also verify a plan with per-model weekly lines
  ("Current week (Opus only)"): the parser handles it, but there is no real sample yet.

## 2. Several accounts per tool — **open**

Want: show every account on the machine (e.g. two Claude logins, work + personal) and plan
across all of them.

How each tool separates accounts:
- Claude Code: `CLAUDE_CONFIG_DIR=<dir>` selects a whole profile (credentials, settings,
  transcripts). `claude -p /usage` honours it.
- Codex: `CODEX_HOME=<dir>`.
- Antigravity / agy: not yet known. Check whether `agy` reads a profile/config-dir env var or
  `--settings`; `~/.gemini/antigravity/` vs `antigravity-ide/` suggests per-app data dirs.

Design sketch (no code yet):
```yaml
providers:
  claude-work:
    type: claude            # which collector/launcher to use; default = the key
    env: {CLAUDE_CONFIG_DIR: "C:/Users/me/.claude-work"}
  claude:                   # the default profile
```
- `ProviderConfig` gains `type` and `env`; collectors/launchers take `env` and pass it to
  subprocesses (and use it instead of `~/.claude` for files).
- The planner already treats each provider key as its own pool, so nothing changes there.
- `agm doctor --discover` could list candidate profile dirs (`~/.claude*`, `~/.codex*`).
- Accounts only used in a browser (claude.ai) have no local source: manual readings only.

## 3. Launch agents from Agent Manager — **partly** (2026-12-04)

Built: `agm open <agent> [--task ID]` and the dashboard's **Open** buttons start an
interactive session in a new terminal window (Windows), in the task's linked repo, seeded with
the task title. Off Windows the command to run is printed instead.

Open:
- macOS (`open -a Terminal` / iTerm AppleScript) and Linux (`x-terminal-emulator -e`) launchers.
- Opening the *desktop apps* (Antigravity window, Codex app) instead of the CLI: `antigravity`
  CLI shim exists (`antigravity.cmd`); Codex desktop has no documented deep link yet.
- Auto-`agm start <task>` when a task is opened, and auto-`done` prompt when the window closes.

## 4. One prompt box for small one-off work ("quick ask") — **partly** (2026-12-04)

Built: dashboard **Ask** box and `agm ask "..." [--tier] [--agent] [--run|--open]`.
The prompt is planned like an urgent unsaved S-size task next to the open tasks, so it goes to
the agent with the most room that the plan can spare (same reserve/pacing/caps rules).
Runs are **read-only**: Claude `--permission-mode plan`, Codex `exec --sandbox read-only`,
agy `--mode plan`, in a scratch dir; prompts go on stdin (or as an argv item to a real .exe,
never through a shell).

Open:
- **Cost learning**: read usage before/after each ask and feed the ledger (like `agm done`),
  so routing learns what a "quick" ask really costs per agent.
- **Smarter tiering**: today the user picks Quick/Normal/Deep. Could guess from prompt length,
  attached files, keywords ("prove", "refactor", "design") — deterministic, no LLM, overridable.
- **Context**: attach files or a repo folder (would need a write-capable mode with confirmation).
- **History**: keep the last N asks + answers in `state/asks/` and show them in the UI.
- **Streaming** output (`--output-format stream-json` for Claude/agy, `codex exec --json`).
- **Fallback**: if the chosen agent fails (not signed in, rate-limited), retry on the next one.

## 5. Token-saving tools in the UI — **done** (links), **open** (integration)

The dashboard links popular open-source projects (picked by adoption, verified Dec 2026):
Ponytail (DietrichGebert/ponytail), Caveman (JuliusBrussee/caveman), RTK (rtk-ai/rtk),
ccusage (ryoppippi/ccusage), claude-token-optimizer, and GitHub's `token-optimization` topic.
Note: published savings are mostly maintainer-reported; JetBrains' independent A/B test of
Ponytail found a real but 2–4× smaller saving than advertised, and a plain SKILL.md install
often didn't activate without a SessionStart hook.

Open:
- Detect which of these are installed per agent (Claude plugins list, `rtk` on PATH) and show
  "installed / not installed".
- Measure the effect with our own ledger: compare actual cost per task size before/after.
- Surface Claude's own `/usage` "What's contributing" hints (e.g. "59% start fresh: /clear")
  in the dashboard — they come free with the `/usage` call.

## 6. Smaller things

- **Codex unused but enabled** soaks up work (0% used looks like the most room). Options: a
  per-provider `weight`/`priority` in config, or "only use when others are hot". For now:
  `enabled: false`, or per-task `--agent`. (`preferred_agents` only boosts, it doesn't exclude.)
- **Model names drift** (Antigravity renamed models): read `agy models` / `claude` model list
  at `agm init`/`doctor` and warn when config names don't exist.
- **Tray / menu-bar app** with the three "% left" numbers (roadmap). Notifications: done, `agm alerts`.
- **Team mode**, **API routing proxy** — see `SPEC.md`.
