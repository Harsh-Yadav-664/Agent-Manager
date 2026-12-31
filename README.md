# Agent Manager

**Never run out of AI quota before the work that matters.**

Agent Manager reads your live quota on **Claude**, **Codex**, **Antigravity** and pay-as-you-go
**APIs**. It combines that with your deadlines, priorities and per-project caps and builds a
daily plan. The plan says which task to run on which agent and at which model tier. Your agents
read the plan themselves, through `AGENTS.md` / `CLAUDE.md` or MCP, and report back when they
finish.

- **Deadline-first.** Work that is due before the reset gets quota first. Backlog work can't use it up.
- **Per-project caps.** For example, `kaggle: 40%` stops one project from eating the whole week.
- **Reserve + excluded slice.** Keep a share free for unplanned work, and a share the plan never touches.
- **Right model for the job.** Each task has a minimum tier (high / mid / low), mapped to Opus /
  Sonnet / Haiku, Codex reasoning effort, or Antigravity models.
- **Picks the agent with headroom.** Work goes where quota would otherwise reset unused, and new
  work avoids an agent whose 5-hour window is hot.
- **Alerts.** Deadline at risk, burning faster than pace, use-it-or-lose-it before a reset.
- **Learns real costs.** Task sizes are calibrated from actual usage deltas as tasks finish.
- **Zero tokens to plan.** The planner is deterministic code with no LLM calls.

```
┌ Budgets ───────────────────────────────────────────────────────────────┐
│ Claude   62% used · 28% plannable · resets Sat 23:22 · 5h 30%  live    │
│ Codex    20% used · 70% plannable · resets Tue 18:22           live    │
├ Today ─────────────────────────────────────────────────────────────────┤
│ P0 Finish assignment report      → Codex · medium effort    6%         │
│ P1 Kaggle submission (due Sat)   → Codex · high effort     27%         │
│ P3 Fix README typo               → Claude · haiku           1%         │
└────────────────────────────────────────────────────────────────────────┘
```

![Today: every agent's week, and what to start with](docs/images/today.png)

## Install

**Windows app.** Download `AgentManager-Setup.exe`, open it, and answer three questions. It needs no
Python, terminal or administrator rights. There is no release yet: each
[Windows app build](https://github.com/Harsh-Yadav-664/Agent-Manager/actions/workflows/app.yml) has the
installer under *Artifacts* (sign in to GitHub to download it). It isn't signed yet, so Windows may
warn; choose *More info*, then *Run anyway*.

**Any system, with Python 3.10+.**

```bash
pipx install git+https://github.com/Harsh-Yadav-664/Agent-Manager
# or
uv tool install git+https://github.com/Harsh-Yadav-664/Agent-Manager
```

## Quick start

```bash
agm init                                   # creates ~/.agent-manager/{config,tasks}.yaml
agm hook install claude                    # exact Claude quota via Claude Code's status line
agm task add "Finish DBMS assignment" -P college -p P0 --due 2026-12-12
agm task add "Feature engineering v3" -P kaggle -s L -t high -a codex
agm plan                                   # or: agm dashboard  (one-click UI)
agm link ~/code/kaggle-comp -P kaggle      # agents in that repo now follow the plan
agm schedule install --at 09:00            # refresh every morning
```

The same screens as the app open in a browser with `agm dashboard`, on `127.0.0.1` only. For the window
and tray icon, install with the `app` extra
(`pipx install "agent-manager[app] @ git+https://github.com/Harsh-Yadav-664/Agent-Manager"`) and run `agm app`.

## The app

- **Today**: whether everything fits, each agent's week (used, planned, kept free) and what to start with.
- **Tasks**, **Projects**, **Agents**: add and edit work, limit a project, link its folder, turn agents on
  or off, and see what to do when one can't be read.
- **Waiting for you** (optional): which Claude Code session needs your permission, hit its limit or finished.
  It adds a background hook to Claude Code. Prompts and answers are never stored.
- **Ask**: a one-off question goes to the agent that can spare the quota. It can read, not change files.
- **Review**: what got finished this week, what is stuck, and where the quota went.
- **Settings**: reserve, alerts and quiet hours, start with Windows, backups.

Closing the window keeps it in the tray, where it can alert you. Uninstalling keeps your tasks and settings.

## Desktop alerts

In the app: Settings, Alerts. Without it:

`agm alerts on` (Windows) checks every 15 minutes and notifies you when an agent hits its limit, when it
is available again, and when a deadline is in trouble. Each is sent once. Quiet hours are 22:00 to 08:00;
change them under `alerts:` in `config.yaml`. On macOS and Linux, keep `agm alerts watch` running.
`agm alerts off` stops it. Nothing is sent off your computer.

## How agents use it

`agm link <repo> -P <project>` adds a short block to the repo's `AGENTS.md`, which Codex and
Antigravity read natively. It also makes `CLAUDE.md` import it with `@AGENTS.md`, creates a
`STATUS.md`, and keeps `.agent-manager/PLAN.md` in the repo up to date with that project's slice
of the plan.

For two-way updates, add the MCP server (`agm mcp config` prints the snippets):

```bash
claude mcp add agent-manager -- agm mcp
```

| MCP tool | What it does |
|---|---|
| `get_next_task(agent, project?)` | The next task assigned to this agent, with tier/model, and any `held` by another session |
| `report_progress(task_id, status, note?)` | `doing` / `done` / `blocked`; re-plans and returns the next task |
| `get_plan(project?)` | The plan as Markdown |
| `get_budget()` | Remaining quota per agent |
| `add_task(...)` | Add a task |
| `connect_agent(name, kind?)` | A tool we don't know adds itself, once you agree |
| `report_usage(agent, windows?, spent_usd?)` | An added agent says how much it has used |

Only the planner writes the plan. Agents read it and report back, so nobody pays tokens to
re-explain what changed.

### Use something else?

Add any other coding agent, local model or paid API on the Agents screen or with `agm agent add`. GitHub
Copilot, OpenCode, Aider, Grok Build and Ollama are ready-made. Tools can report their own usage with a
command, a script or MCP, and you can share an agent you set up as a small text.
See [docs/ADD_AN_AGENT.md](docs/ADD_AN_AGENT.md).

## Where the numbers come from

Every reading is labelled **live**, **estimate**, **manual** or **unknown**. If live data
fails, the planner falls back to the last good reading, then to an estimate or a manual
reading, and finally to priority-only ordering. Full details are in
[docs/DATA_SOURCES.md](docs/DATA_SOURCES.md).

| Agent | Live source | Fallbacks |
|---|---|---|
| Claude (Code + chat, one pool) | Claude Code status line hook; with no session open, `claude -p /usage` | opt-in OAuth usage endpoint, transcript estimate, manual |
| Codex | `codex app-server` → `account/rateLimits/read` | latest session log snapshot, manual |
| Antigravity | local language server (app open) or official `agy -p /usage` (app closed) | manual |
| Anthropic API | Admin API cost report (`ANTHROPIC_ADMIN_KEY`) | manual spend |
| OpenAI API | Admin API costs (`OPENAI_ADMIN_KEY`) | manual spend |

**Terms of service.** Anthropic restricts using Claude subscription OAuth tokens in third-party
tools, so the OAuth probe is **off by default**. The default Claude source is Claude Code's own
status line feed. For Antigravity, Agent Manager reads only the local language server and never
signs in to Google with Antigravity's credentials. Reading usage never sends prompts: the
vendor CLIs' `/usage` commands run locally with 0 tokens. Only **Ask** / `agm ask --run` and
**Open**, which you trigger, run a prompt, through the vendor's own CLI.

Manual readings work for anything:

```bash
agm usage set claude --weekly 40 --resets "sat 18:00"
agm usage set openai-api --spent 12.50
```

## Configuration

`~/.agent-manager/config.yaml` (override the folder with `AGM_HOME`):

```yaml
week:
  reserve_pct: 10        # kept free for unplanned work
  excluded_pct: 0        # never planned (e.g. everyday chat)
  pacing: true           # spread budget across the days left
providers:
  claude: {models: {high: opus, mid: sonnet, low: haiku}}
  codex:  {models: {high: high, mid: medium, low: low}}   # reasoning effort
  anthropic-api: {enabled: true, kind: api, monthly_budget_usd: 50}
projects:
  kaggle: {cap_pct: 40, preferred_agents: [codex, antigravity]}
  college: {priority_boost: 1}
costs:
  subscription: {S: 0.02, M: 0.06, L: 0.15, XL: 0.30}   # share of a weekly window, mid tier
  tier_multiplier: {low: 0.35, mid: 1.0, high: 1.8}
```

Tasks live in `~/.agent-manager/tasks.yaml`. You can edit that file by hand or use
`agm task add/edit/list/rm`.

## Commands

| Command | |
|---|---|
| `agm plan` | Read usage, plan, write `PLAN.md` + `plan.json` |
| `agm app` | The desktop app (`--hidden` starts it in the tray, `--stop` closes it) |
| `agm dashboard` | The same screens in a browser |
| `agm ask "..." [--tier low] [--run \| --open]` | Route a one-off prompt to the best agent; run it read-only or open a session |
| `agm open <agent> [--task ID]` | Open an agent in a new terminal (in the task's repo) |
| `agm next [-a codex] [--later]` | Next task that can start now; `--later` also offers work planned for later |
| `agm start / done / block <id>` | Update a task (learns its real cost) |
| `agm agent list / add / share / remove` | Any other agent, model or tool |
| `agm usage [set/clear]` | Show or enter usage |
| `agm usage report <agent>` | Take usage from a script, as JSON on standard input |
| `agm doctor` | Check every data source and how to fix it |
| `agm link <repo> -P <project>` | Wire a repo's agents to the plan |
| `agm hook install claude` | Claude Code status line hook (keeps your existing one) |
| `agm mcp` / `agm mcp config` | Run the MCP server / print client config |
| `agm continue <id> [--with AGENT]` | Carry on with an interrupted task in another agent, with a short brief |
| `agm backup` / `list` / `restore <name>` | Copies of your tasks, settings and history. One is made by itself before the first change of each day and after an update; the last 14 are kept |
| `agm release <id>` | Put a task nobody is working on back in the queue |
| `agm alerts on` / `off` / `status` | Desktop alerts for limits and deadlines |
| `agm schedule install --at HH:MM` | Daily refresh (Task Scheduler on Windows, cron elsewhere) |
| `agm schedule status` / `enable` | Is the daily refresh working / turn it back on |

## How it compares

| | Meters (ccusage, usage bars) | Routers (AgentPool, cedr, llm-router) | Agent Manager |
|---|---|---|---|
| Live quota | ✓ | ✓ | ✓ |
| Deadlines & priorities | — | — | ✓ |
| Per-project caps, reserve | — | — | ✓ |
| Plan agents read themselves | — | — | ✓ (AGENTS.md + MCP) |
| Subscriptions **and** APIs in one plan | partly | partly | ✓ |

## Roadmap

Team mode (shared budgets, per-developer caps, hosted dashboard), an API routing proxy
(LiteLLM / OpenRouter), automatic usage for more agents and a phone app. See [docs/SPEC.md](docs/SPEC.md), and [docs/IDEAS.md](docs/IDEAS.md) for research
and ideas not built yet (multiple accounts per tool, smarter quick-ask routing, ...).

## Development

```bash
pip install -e ".[dev]"
pytest && ruff check src tests
```

MIT licensed.
