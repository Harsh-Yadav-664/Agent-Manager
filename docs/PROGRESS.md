# Progress and handover

Shared by every coding agent working here (Claude, Codex, Antigravity) and by the owner.
**Read this first; update it in the same commit as your change.** Engineering only: this repo is
public, so product, pricing and competitor notes stay in the owner's private roadmap.

## How to continue someone else's session

1. `git fetch`, check out the branch under "Now", and run the checks in `CLAUDE.md`.
2. Take the first unticked item below. One item per commit or PR.
3. Reproduce the problem with a failing test, then fix it. Never weaken a test to get green.
4. Tick the item, name its test, and rewrite "Now". Add a log line only if the next agent needs it.
5. Never touch the owner's real `~/.agent-manager`, schedule or accounts while developing. Tests
   run in a sandbox home (see `tests/conftest.py`); for manual runs set `AGM_HOME` to a temp folder.

## Now

- Release A and B (R01–R13) are on `claude/project-thread-enxw05` (PR 1). `claude/project-thread-xqbsoi`
  (PR 2) builds on it with Release C, the desktop app (Release D) and agents people add themselves (Release E). Both await the owner's review;
  merge PR 1 first.
- **Next: D7** (needs the laptop), then C4. Failing scenario for C4: a Codex task that ran next to other Codex work gets the default cost,
  although its session log holds token counts and percentages.
- **Needs the owner's laptop:** compare a logged task cost with the change `agm usage` shows for the
  same task; run `agm alerts on` and see a real notification; try `agm continue` between two real agents.

## Release A: recommendations can be trusted

- [x] **R01** Tests don't depend on today's date.
      `test_agy_fixture_before_and_after_its_reset`
- [x] **R02** CLI, MCP, dashboard, status line and linked `PLAN.md` answer from one current plan.
      `tests/test_current_plan.py`
- [x] **R03** Freshness is judged per provider and window; an unread reset is not an exact 0%.
      `tests/test_freshness.py`
- [x] **R04** Hard limits hold for every task, whatever its priority; impossible settings are
      rejected. `tests/test_limits.py`
- [x] **R05** "Next" means runnable now, with a reason and retry time when nothing is.
      `tests/test_next_and_deadlines.py`
- [x] **R06** Overdue, blocked, paused and unreachable deadlines raise one alert each.
      `tests/test_next_and_deadlines.py`
- [x] **R07** Schedule health in `agm schedule status`, `agm doctor` and the dashboard. Never
      switched on silently. `tests/test_cli_and_servers.py`

## Release B: allocation and accounting

- [x] **R10** Reporting "done" twice charges once; reopening starts a new attempt.
      `tests/test_accounting.py`
- [x] **R11** Opening a task records a start; only clean samples feed cost learning.
      `tests/test_measure.py`
- [x] **R09** Ask shows which planned task it would displace before it runs. `tests/test_ask.py`
- [x] **R12** Ask only picks installed agents, and each model is planned against its own limits.
      `tests/test_ask.py`, `tests/test_model_limits.py`
- [x] **R13** Two processes can't lose each other's edits; a running task has one owner and keeps its
      agent. `tests/test_ownership.py`
- [x] **R08** Move one flexible task before deferring a task only one agent can do. `tests/test_moves.py`

## Release E: any agent

- [x] **E1** Add, edit, share and remove any agent, model or tool, in the app and with `agm agent`. Its
      commands run without a shell. `tests/test_agents.py`
- [x] **E2** Usage from a command, a script, MCP or by hand. `tests/test_agents.py`
- [x] **E3** Unknown tools can connect themselves over MCP, without setting commands.
- [ ] **E4** Try a ready-made agent with a signed-in account; add usage commands for the popular ones.

## Release C: see trouble in time

- [x] **C1** Task cost from Claude Code's local logs, so parallel work and rounded percentages no longer
      hide it. `tests/test_log_costs.py`
- [x] **C2** Desktop alerts for limits, recovery and deadlines (`agm alerts`). `tests/test_alerts.py`
- [x] **C3** The dashboard shows how long work has been in progress and can release it; after a day an
      alert points it out. `agm release`. `tests/test_ownership.py`
- [x] **C5** Continue an interrupted task in another agent, after showing a brief (goal, notes, git
      branch and changed file names) and what it displaces. `agm continue`. `tests/test_continue.py`
- [x] **C6** Automatic daily backup of the user's data, and `agm backup restore`. `tests/test_backup.py`
- [ ] **C4** Cost from Codex session logs, which hold token counts and percentages side by side.

### Release D: a real app

- [x] **D1** New screens for desktop and phone widths: Today, Tasks, Projects, Agents, Ask, Review, Settings.
      `web/app.js`, `dashboard.py`, `tests/test_app.py`
- [x] **D2** Settings are edited in the app and keep the comments in `config.yaml`. `settings.py`
- [x] **D3** First-run setup without a terminal. `appstate.py`
- [x] **D4** Every agent without a live reading says what to do about it. `providers/help.py`
- [x] **D5** `agm app`: window, tray icon, alerts, start with Windows, one copy at a time. `desktop.py`
- [x] **D6** Windows installer, built on GitHub and tested there by installing, using, updating while in
      use, and uninstalling. `packaging/`, `.github/workflows/app.yml`
- [x] **D9** Claude Code sessions that wait for permission, stopped at a limit or finished show on Today and
      notify once. Opt-in. `sessions.py`, `tests/test_sessions.py` (with real events of 2.1.358)
- [x] **D10** The brief for the next agent can be edited or only copied before anything opens.
- [ ] **D7** Tried on the owner's laptop with real agents: window, a notification, sign-in start, connect.
- [ ] **D8** Signed installer and a first public release (the owner decides).

## Design decisions

- **One set of screens.** The app window, the browser and later a phone show the same page. It has no
  build step and no framework, and escapes every value unless it was made by the `h` template.
- **The page never waits for an agent.** `/api/state` answers from the last plan and reads in the background.
- **The headline never says "fits" for work on an agent that can't be read.**
- **The window has no script bridge.** The page only talks to the local server, under a strict CSP, so the
  browser and the app behave the same. Use `run_js`, not `evaluate_js` (it needs `eval`, which CSP blocks).
- **A session event is a fact, silence is not.** Hooks run in the background without a shell, so they can't
  block Claude. No event says that a question was answered, so a transcript changed since then means it was.
  Prompts and answers are never stored.
- **The installer never closes programs itself.** Windows' restart manager sends Ctrl+C to the whole console,
  which would end the agent that started our MCP server. `agm app --stop` ends only our own programs.
- **Uninstalling undoes only what starts that very copy**, so a copy run from source keeps working.

- **Quality is not freshness.** `quality` = how a number was measured, fixed for good.
  `ProviderUsage.freshness(at)` = whether it still holds: `current`, `stale`, `reset-unverified`,
  `unknown`. Automatic readings are current for 30 minutes, manual ones for 24 hours.
- **Unconfirmed work is still shown, but labelled.** `Assignment.confirmed` is true only for a
  current exact or manual reading. MCP `get_next_task` adds `status` (`confirmed`, `unconfirmed`,
  `no_task`, `unavailable`) and keeps its old fields. Agents must ask before starting unconfirmed work.
- **`service.current_plan()` is the only way to read a plan to act on.** `load_plan()` may be out of
  date and is for history only. `replan()` republishes after an edit without probing vendors.
- **A failing provider is retried every 10 minutes**, not on every call; its last reading is kept
  for 7 days for display.

- **The reserve is part of the share.** With share S, excluded E, reserve R and used U: the hard
  limit is S − E, normal work may use S − E − R − U, urgent work S − E − U. A project cap applies per
  provider and is checked from our own ledger, so it also holds when usage is unknown.
- **Later work is never offered unasked.** `agm next --later` or MCP `include_later` pulls it forward;
  it was already checked against the same caps and budgets.
- **A claim lasts until someone ends it.** There is no expiry: silence doesn't prove a session has
  stopped. A new session is told about `held` tasks and may take one over only if the user agrees.
- **A cost sample is clean, comes from logs, or teaches nothing.** Clean means nothing else ran on the
  agent. Logs count tokens in the task's repo, so work elsewhere is fine but another task in the same
  repo isn't. Learned costs need five samples; until then the defaults apply and the plan says so.
- **Alerts are few.** One notification per check, each item once, nothing from an unconfirmed reading,
  nothing in quiet hours, and never switched on silently.
- **A flexible task moves only if nobody loses.** At most 60 trial plans; no placed task may end up worse.
- **A brief holds facts, not claims.** It never says what works, never includes file contents, and is
  shown before anything opens. Moving a session's full history is left to the agents' own tools.
- **Only the user sets commands.** An added agent's commands come from the app, the CLI or config.yaml,
  and a shared one is shown before it is saved. Nothing sent over MCP may set or change one.
- **An agent's own usage report never confirms work.** It may be made up; a script's or command's isn't.
- **Users never have to protect their own data.** `store.locked()` makes a backup before the first change of
  a day or version. File formats only gain optional fields; anything else needs a migration with a test.
- **One attempt, one charge.** The ledger key is task, attempt and provider; the last report wins.
  Blocked work counts as spend only when measured, and never teaches task costs.

## Known limits

- Only Claude Code reports its sessions. After an app update, agents get the MCP server back in new sessions.
- Which task a session works on is known only when its folder is linked and one task there is in progress.
- `PLAN.md` is a file and can't update itself. It prints a "valid until" time; task commands
  rewrite it, but a hand edit of `tasks.yaml` reaches it only when something next asks for the plan.
- The first request after a reading expires waits for the vendor CLI (about 6 to 12 s).
- An agent with a reading but no CLI still gets tasks: it may be a desktop app. With neither, it gets none.
- Costs from logs treat every model's tokens alike and assume all Claude use is logged here. Chat on
  claude.ai isn't, so they lean high.
- Alerts run in the background on Windows only; elsewhere `agm alerts watch` must stay open.
- A running task is planned at its full cost even when part of it already shows in the reading, so
  the plan is on the cautious side.
- Quota used by a task that is released instead of finished is not charged to its project.
- An agent used outside Agent Manager can't be seen, so it can still inflate a "clean" cost sample.
- A hand edit of `tasks.yaml` saved at the same moment as an `agm` write can still be lost: editors
  don't take our lock.
- After an unread reset the next reset time is projected from the window length. It is approximate.

## Log

- 2026-12-31: Release E. 12 browser steps with a stand-in tool. Preset commands were checked against docs
  and `--help` (Copilot 1.0.129, OpenCode 1.19.6), never signed in. Cursor is left out: its CLI docs now
  redirect to Grok Build. Gemini CLI is left out: Google replaced it with Antigravity's.
- 2026-12-30: Release D. Checked in a browser with 29 click-through steps at 1280 px and screenshots at
  390 px; the window itself is checked by the Windows build.
- 2026-12-30: First live check on the owner's laptop. Claude Code 2.1.358 words `/usage` differently, so
  Claude read as unknown; fixed. agy's own error (account needs verifying) is now shown. When testing by
  hand in Git Bash, `/usage` is rewritten to a path and becomes a real prompt: call it from Python.
- 2026-12-30: C6. Data written by `aa70656` was opened, edited and read back by this branch and the reverse.
- 2026-12-28: C1–C3, C5, and agents that aren't on this computer get no tasks.
- 2026-12-28: R08, R09, R11–R13. The laptop session went offline before updating this file; a cloud
  session checked the pushed code and fixed four ownership and error-handling gaps.
- 2026-12-28: R04–R07 and R10.
- 2026-12-28: R01–R03. A test that called `monkeypatch.undo()` briefly ran against the real home
  folder and overwrote its config; the file was restored and verified by hash. The whole test process
  now starts in a sandbox home, with a test for it.
