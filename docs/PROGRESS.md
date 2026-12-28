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

- Branch: `claude/project-thread-enxw05` (from `aa70656`). R01–R03 done, awaiting the owner's review.
- **Next: R04.** Failing scenario: a project with `cap_pct: 0` still gets a task when the provider's
  usage is unknown, and a P0 XL task (30%) is scheduled on a provider with `share_pct: 20`.

## Release A: recommendations can be trusted

- [x] **R01** Tests don't depend on today's date.
      `test_agy_fixture_before_and_after_its_reset`
- [x] **R02** CLI, MCP, dashboard, status line and linked `PLAN.md` answer from one current plan.
      `tests/test_current_plan.py`
- [x] **R03** Freshness is judged per provider and window; an unread reset is not an exact 0%.
      `tests/test_freshness.py`
- [ ] **R04** Hard limits hold for every task: zero caps with unknown usage, `share_pct` for P0,
      validated percentages in config. (`planner.make_plan`, `planner._make_pool`, `config.py`)
- [ ] **R05** "Next" means runnable now. Exhausted 5-hour window returns a reason and retry time;
      later work is pulled forward only on request. (`Plan.next_for`)
- [ ] **R06** Overdue and blocked deadlines raise an alert even when the budget fits.
- [ ] **R07** Show schedule health (disabled, missed, last success). Never re-enable it silently.

## Release B: allocation and accounting

- [ ] **R10** Reporting "done" twice charges once; reopening starts a new attempt.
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

## Known limits of R01–R03

- `PLAN.md` is a file and can't update itself. It prints a "valid until" time; task commands
  rewrite it, but a hand edit of `tasks.yaml` reaches it only when something next asks for the plan.
- The first request after a reading expires waits for the vendor CLI (about 6 to 12 s).
- After an unread reset the next reset time is projected from the window length. It is approximate.

## Log

- 2026-12-28: R01–R03. A test that called `monkeypatch.undo()` briefly ran against the real home
  folder and overwrote its config; the file was restored and verified by hash. The whole test process
  now starts in a sandbox home, with a test for it.
