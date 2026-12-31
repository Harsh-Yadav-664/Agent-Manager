# Add any agent, model or tool

Claude, Codex and Antigravity are built in. Anything else you can add yourself: another coding agent, a
local model, a paid API, or a website you only use in the browser. It gets its own place in the plan.

- **In the app:** Agents, then **Add an agent**. Pick a ready-made one or "Something else".
- **In a terminal:** `agm agent add --preset ollama`, or
  `agm agent add "My Tool" --open "mytool --model {model} {prompt}"`. `agm agent list` shows them all.
- **From the tool itself:** give it the MCP server (`agm mcp config`) and ask it to connect itself. It can
  add its name with `connect_agent`. It can't set commands; only you can.

Only the name is required. Everything else makes it do more.

| Setting | What it's for |
|---|---|
| Kind | `subscription` (a limit that resets), `api` (you pay for use) or `local` (no limit) |
| Models | One per kind of work: light, standard, strongest. Work without a model is not given to it. All empty means any work |
| `open` | Starts a session. Without it, you open the tool yourself |
| `ask` | Answers one question. **It must not change files**, because Ask promises that |
| `usage` | Prints how much is used, see below |

## Commands

Commands run directly, not through a shell, so pipes and `&&` don't work. Put those in a script.

- `{model}`: the model for the task. `{prompt}`: the task or question. `{folder}`: the project's folder.
- An option without a value is left out: `--model {model}` disappears when no model is set.
- `{prompt}` has to be its own argument (`{prompt}` or `--prompt={prompt}`) and can't be given to a shell
  such as `cmd` or `bash`, which would run it.
- Without `{prompt}`, `ask` gets the question on standard input.
- On Windows, tools installed with npm are often `.cmd` files. Those can't safely be given a prompt as
  an argument: use standard input for `ask`; for `open`, you paste the task in.

## Tell the plan how much is used

Without a reading, the plan still gives the agent work, but marks it unconfirmed. There are four ways:

1. **A usage command**, run every 10 minutes. It prints the JSON below and exits with 0.
2. **Your own script**, whenever it likes: `mytool-usage | agm usage report my-tool`.
3. **The agent itself**, with the MCP tool `report_usage`. An agent can get this wrong, so it counts as
   an estimate and never confirms work by itself.
4. **By hand** in the app, or `agm usage set my-tool --weekly 40`.

```json
{
  "windows": [
    {"name": "weekly", "used_pct": 42, "resets_at": "2027-01-04T09:00:00Z"},
    {"name": "daily", "used": 120, "limit": 300}
  ],
  "spent_usd": 12.5
}
```

- `windows`: one per limit. `name` is `5h`, `daily`, `weekly` or `monthly`; or give `hours`.
- `used_pct` (0 to 100), or `used` and `limit` in any unit.
- `resets_at`: ISO 8601 (UTC if it has no offset) or Unix seconds. Optional, but the plan is much better with it.
- `spent_usd`: this month's spending, for `api`. It's compared with the monthly budget you set.
- Give `windows`, `spent_usd` or both. Other fields are ignored.

A usage command should read the tool's own local data or its official command. Don't use a
subscription's sign-in token to call the vendor's servers: most vendors forbid it.

## Share one

**Share** in the app, or `agm agent share my-tool > my-tool.yaml`, gives a small text without your usage,
budget or tasks. The other person pastes it under "Add an agent", or runs
`agm agent add --file my-tool.yaml`. They see its commands before anything is saved. Only add agents from
people you trust, because the commands run on your computer.

```yaml
name: My Tool
kind: subscription
models: {mid: big-model, low: small-model}
open: mytool --model {model} {prompt}
usage: mytool usage --json
```

A tool many people use can become a ready-made one: open a pull request that adds it to `PRESETS` in
`src/agent_manager/agents.py`, with a link to the documentation of its commands.

## Ready-made ones

Checked on 31 December 2026 against each tool's documentation or `--help`, not with a signed-in account.

| Tool | Starts | Answers questions | Why not |
|---|---|---|---|
| GitHub Copilot CLI | yes | yes, in plan mode | |
| OpenCode | yes | no | its plan agent can't edit files but may still run commands |
| Aider | yes | no | |
| Grok Build | yes | no | |
| Ollama | yes | yes | |

None of them has a usage command yet, so usage is entered by hand or reported.
