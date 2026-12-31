# Agent Manager — product spec (v0.1)

## Problem

People and teams pay for several AI agents (Claude, Codex, Antigravity) and APIs. Quotas reset
on rolling windows and unused quota is lost. In practice:

- one project eats the whole weekly quota in 2–4 days;
- important deadline work gets forgotten or starved;
- quota is left unused at reset because nobody checked;
- every agent needs re-explaining what to work on.

Meters already exist (ccusage, usage-cli, ai-limits, menu-bar apps). Routers exist
(AgentPool, cedr, llm-router). Manual planners exist (SprintFleet skill). What we add is live
quota combined with deadlines, priorities and per-project caps in one plan that agents read.

## Positioning

> Never run out before the work that matters.

Teams: *AI spend follows your priorities.*

## What v0.1 does

1. **Collect** usage for Claude, Codex, Antigravity, Anthropic API, OpenAI API with fallbacks
   (see `DATA_SOURCES.md`). Each reading is labelled exact / estimated / manual / unknown.
2. **Plan** deterministically (no LLM, zero tokens):
   - deadline-first, then priority;
   - per-project caps (e.g. "Kaggle ≤ 40% of the week");
   - a reserve for unplanned work and an excluded slice the plan never touches;
   - model tier per task (high / mid / low) mapped to each agent's models;
   - pick the agent with the most headroom relative to time left;
   - daily pacing so the week isn't burnt on Monday;
   - deadline-at-risk alerts, 5-hour-window alerts, use-it-or-lose-it nudges.
3. **Calibrate** task-size costs from real usage deltas reported when tasks finish.
4. **Deliver** the plan as `PLAN.md` + JSON, a local dashboard, an MCP server for agents,
   and pointers in each repo's `AGENTS.md` / `CLAUDE.md`.
5. **Run** on demand (`agm plan`), from the dashboard's one-click refresh, or daily via the
   OS scheduler (`agm schedule install`).

## Units

Everything is a **fraction of a provider's budget window** (weekly quota for subscriptions,
monthly USD cap for APIs). Task cost = size → fraction, per tier, per provider, calibrated.

## Agent contract

Agents read the plan (file or MCP `get_next_task`) at session start and call
`report_progress` at the end. Only the planner edits the plan. Per-repo `STATUS.md` holds
project status so any agent can pick up without chat history.

## Out of scope for v0.1 (Later)

- Team / org mode: shared budgets, per-developer caps, SSO, admin UI, hosted dashboard.
- Request-level routing proxy for APIs (LiteLLM / OpenRouter integration).
- Fully automatic agent sessions (v0.2 can open a session or run a read-only one-off ask; see IDEAS.md).
- LLM-assisted task sizing.
- Phone app with the same screens. (The Windows tray app and notifications are built.)
- Automatic usage for more tools. Any tool can already be added by hand: [ADD_AN_AGENT.md](ADD_AN_AGENT.md).
