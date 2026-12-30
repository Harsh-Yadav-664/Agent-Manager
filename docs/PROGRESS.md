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

- Branch: `claude/project-thread-enxw05` (from `aa70656`). Release A (R01–R07) and R10 are done,
  awaiting the owner's review.
- **Next: R09.** Failing scenario: with 83.7% used and a 10% reserve, a planned 6% task fits. A 0.7%
  Ask is approved without a word and pushes that task out of the plan.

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
- [ ] **R11** Opening a task records a start; only clean samples feed cost learning.
- [ ] **R09** Ask shows which planned task it would displace before it runs.
- [ ] **R12** Check that an agent is installed before choosing it.
- [ ] **R13** Two processes can't lose each other's task edits; a `doing` task keeps its agent.
- [ ] **R08** Move one flexible task before deferring a task only one agent can do.

## Design decisions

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
- **One attempt, one charge.** The ledger key is task, attempt and provider; the last report wins.
  Blocked work counts as spend only when measured, and never teaches task costs.

## Known limits

- `PLAN.md` is a file and can't update itself. It prints a "valid until" time; task commands
  rewrite it, but a hand edit of `tasks.yaml` reaches it only when something next asks for the plan.
- The first request after a reading expires waits for the vendor CLI (about 6 to 12 s).
- When a provider has several 5-hour windows, the fullest one decides for all its models (R12).
- A very late retry of "done" from an old session would finish a reopened task; telling attempts apart
  needs a token per attempt (R13).
- Opening a task from the dashboard still records no start, so its cost is not measured (R11).
- After an unread reset the next reset time is projected from the window length. It is approximate.

## Log

- 2026-12-30: First live check on the owner's laptop. Claude Code 2.1.358 words `/usage` differently, so
  Claude read as unknown; fixed. agy's own error (account needs verifying) is now shown. When testing by
  hand in Git Bash, `/usage` is rewritten to a path and becomes a real prompt: call it from Python.
- 2026-12-28: R04–R07 and R10.
- 2026-12-28: R01–R03. A test that called `monkeypatch.undo()` briefly ran against the real home
  folder and overwrote its config; the file was restored and verified by hash. The whole test process
  now starts in a sandbox home, with a test for it.
