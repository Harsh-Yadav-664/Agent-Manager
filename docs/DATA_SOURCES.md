# Data sources

How Agent Manager reads usage for each provider, in the order it tries them.
Every reading carries a **quality** label so the planner (and you) know how far to trust it:

| Quality | Meaning |
|---|---|
| `exact` | Read from the provider's own number (same figure its UI shows) |
| `estimated` | Computed from local logs and a calibrated capacity |
| `manual` | Entered by you (`agm usage set ...`) |
| `unknown` | Nothing available; the planner falls back to priority-only ordering |

Quality says how a number was measured. **Freshness** says whether it still holds, per provider:

| Freshness | Meaning |
|---|---|
| `current` | Read in the last 30 minutes (24 hours for manual) with no reset since |
| `stale` | Older than that, or the last attempt to re-read it failed. The number is still shown |
| `reset-unverified` | A window reset after the reading. Usage is assumed to be 0, not measured |
| `unknown` | No usable reading |

Work is marked **unconfirmed** unless it rests on a `current` exact or manual reading. Each provider is
re-read on its own schedule: 10 minutes after the last attempt, or at once when a reset passes.

Last verified: 4 December 2026 on Windows 11 (Claude Code 2.1, Codex, Antigravity 2.35.2, agy 1.5.1). These sources are partly undocumented and can change with any
release, which is why every provider has fallbacks.

## Claude (Pro / Max subscriptions, Claude Code + claude.ai share one pool)

| # | Source | Quality | Notes |
|---|---|---|---|
| 1 | **Claude Code status line hook** (`agm hook claude-statusline`) | exact | Official. Claude Code pipes JSON with `rate_limits.five_hour` / `rate_limits.seven_day` (`used_percentage`, `resets_at` epoch) to the status line command after the first response of a session. We cache the latest snapshot. Your existing status line command keeps working: we chain it. |
| 2 | **`claude -p /usage --output-format json`** | exact | Official CLI. `/usage` runs as a *local command* (`"local_command": "usage"`, 0 tokens, ~6 s) and works with no Claude Code session open. The text lines `Current session: 37% used · resets Dec 4, 7:20pm (Asia/Kolkata)` and `Current week (all models): 74% used · resets ...` are parsed; any answer that did not come from the local command is rejected. Used when the status line snapshot is older than 30 minutes. Turn off with `use_cli: false`. |
| 3 | OAuth usage endpoint `GET https://api.anthropic.com/api/oauth/usage` | exact | **Off by default.** Undocumented; uses the Claude Code OAuth token. Anthropic's terms restrict using subscription OAuth tokens in third-party tools, so this is opt-in (`claude.allow_oauth_probe: true`) at your own risk. Read-only, never used for inference. |
| 4 | Local transcripts `~/.claude/projects/**/*.jsonl` | estimated | Sums tokens in the current 7-day window and divides by a capacity calibrated from past exact readings. |
| 5 | Manual | manual | `agm usage set claude --weekly 40 --resets "sat 18:00"` |

The same transcripts give the cost of one task: tokens logged in its linked repo between start and finish,
divided by the calibrated capacity. Only token counts, times and folders are read, never message text.

## Codex (ChatGPT plans)

| # | Source | Quality | Notes |
|---|---|---|---|
| 1 | `codex app-server` JSON-RPC `account/rateLimits/read` | exact | Official binary. `rateLimits.primary` (5h) / `secondary` (weekly), `usedPercent`, `resetsAt`. |
| 2 | Session logs `~/.codex/sessions/**/rollout-*.jsonl` | exact (stale-aware) | Latest `token_count` event carries `rate_limits.primary/secondary` with `used_percent`, `window_minutes`, `resets_at`. Marked stale once the reset time has passed. |
| 3 | Manual | manual | |

## Antigravity (Google AI plans)

| # | Source | Quality | Notes |
|---|---|---|---|
| 1 | Local language server `GetUserStatus` (Connect-RPC on 127.0.0.1) | exact | Finds the running `language_server*` process and its listening ports. Token: `--csrf_token` on the command line (up to 2.33), or, since **2.34** (desktop app and `agy`), the app's own local discovery record `~/.gemini/antigravity/daemon/hub_<port>.json` (`pid`, `httpsPort`, `httpPort`, `csrfToken`), matched to the process by PID or port. Returns per-model `quotaInfo.remainingFraction` + `resetTime`. Read-only, local. |
| 2 | Official `agy --output-format json -p /usage` | exact | Local command (0 tokens, ~12 s), works with the app closed. `agy` is installed to `~/.gemini/bin/agy(.exe)`. Used when the app isn't running or the local probe fails. Turn off with `use_cli: false`. |

Group quota shape (verified Dec 2026, Antigravity 2.35.2 / agy 1.5.1). The language server's
`RetrieveUserQuotaSummary` and `agy /usage` (`command.data`) return the same structure, camelCase
and snake_case respectively:

```json
{"groups": [{"displayName|name": "Gemini Models",
  "buckets": [{"bucketId|id": "gemini-weekly", "window": "weekly",
               "remainingFraction|remaining_fraction": 0.80, "resetTime|reset_time": "2026-12-08T13:56:56Z"},
              {"bucketId|id": "gemini-5h", "window": "5h", ...}]}]}
```

Each bucket becomes a window `weekly:<group>` / `5h:<group>` (label `Gemini Models · weekly`).
Models in a group share its limits; the most-used weekly group bounds the plan. Only a Gemini
group was returned on the owner's account, so Claude models inside Antigravity have no weekly
figure. Real payloads are in `tests/fixtures/`.
| 3 | Manual | manual | |

We deliberately do **not** call Google's Cloud Code endpoints with Antigravity's OAuth client:
Google states that third-party access with a personal Antigravity login is not permitted.

## API (pay-as-you-go)

| Provider | Source | Quality | Notes |
|---|---|---|---|
| Anthropic | Admin API `GET /v1/organizations/cost_report` | exact | Needs an Admin key (`sk-ant-admin01-...`, org accounts only). Budget is your monthly USD cap. |
| OpenAI | Admin API `GET /v1/organization/costs` | exact | Needs an Admin key. |
| Any | Manual spend | manual | `agm usage set openai-api --spent 12.5` |

API providers are converted to the same "fraction of budget used + reset time" shape as
subscriptions (reset = start of next month), so one planner handles both.

## Agents people add themselves

| # | Source | Quality | Notes |
|---|---|---|---|
| 1 | The usage command the user set | exact | Run without a shell every 10 minutes; prints the JSON in [ADD_AN_AGENT.md](ADD_AN_AGENT.md) |
| 2 | `agm usage report` from the user's script | exact | The newer of this, 3 and 4 is used |
| 3 | MCP tool `report_usage` | estimated | The agent's own word, which it may have made up, so it never confirms work |
| 4 | Manual | manual | |

`local` agents have no limit: they cost nothing in the plan and only need their program to be found.

## Final fallback

If every source for a provider fails, the provider stays usable with quality `unknown`:
tasks are still ordered by deadline and priority and given a model tier, but no budget
math is applied to that provider and the plan says so.
