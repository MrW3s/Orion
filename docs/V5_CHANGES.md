# What's new in Orion 5.0 and 5.1

Version 5.0 = 4.0 + AI assistance (bring your own model, or plug in any AI over MCP)
+ a settings page for every user + home-lab hosting.

The approach comes from FishySchedule v5: **the AI never decides on its own.** Orion works
out what's true and possible from real data, and the model only ranks and explains it.
Whatever the model says is checked before it's shown, and applying a suggestion goes
through the same `TaskService` rules as a person clicking a button. So the model can't
assign someone who isn't on the project or add a dependency that loops.

## AI suggestions (`ai/` app)

| Suggestion | Who | Where | What Orion works out first |
|---|---|---|---|
| Who should do this task | PMs, admins | Project → AI insights → *Who should do it?* | Similar tasks each person finished, their open work across all projects, availability, department. Unavailable people are excluded. |
| Is the project within scope | PMs, admins | Project → AI insights → *Scope check* | Work left vs. the team's current pace → projected end vs. deadline (or planned end). Verdict: within / tight / out of scope / no capacity, plus who the bottleneck is. |
| Can we take on a new project | PMs, admins | Home → *Check team capacity* | Free task-days each person has by the due date, after their open work. Verdict: fits / tight / overcommits. |
| Missing dependencies | Team members, PMs, admins | Project → AI insights → *Missing dependencies* | Phase patterns (design → build → test → launch on the same thing) and date order. Never a loop or one that's already implied. |

**Pace** = task-days a person finished per week over the last 6 weeks (from the activity
log), times their availability (limited = half, unavailable = none). People with fewer than
3 finished tasks get a default of 5 task-days a week until they have history.

Every suggestion works with **no AI model** (Orion's own ranking). With a model connected,
it re-ranks staffing picks with a reason for each, adds its own dependency picks (marked
*AI*), and explains the scope check with up to four concrete actions. The verdict itself
never changes.

New field: `Project.deadline` (optional), set on the insights page.

## Two ways to plug AI in

1. **Your own model** (Settings → AI model): OpenAI or any OpenAI-compatible server
   (OpenRouter, Groq, LM Studio, vLLM), Anthropic, Google Gemini, or Ollama. The key is
   encrypted at rest with a key derived from `SECRET_KEY` and never sent back to the browser
   (only its last 4 characters). *Test connection* checks it. The server can also set a
   default model for everyone (`ORION_AI_*` in `.env`), e.g. Ollama on the home lab.
2. **MCP server** at `/mcp` (Settings → MCP access): Claude Desktop, Claude Code or any MCP
   client connects with a personal access token (stored as a SHA-256 hash, shown once, can
   be revoked). The client acts as that user with that user's permissions. A team member's
   client sees only the tools their role allows.

   | Tool | Changes data | Role |
   |---|---|---|
   | `list_projects`, `get_project` | no | anyone on the team |
   | `team_workload`, `suggest_assignees`, `check_project_scope`, `check_new_project_fit` | no | PM, admin |
   | `suggest_dependencies` | no | team member, PM, admin |
   | `assign_task`, `set_project_deadline` | yes | PM, admin |
   | `add_dependency` | yes (cycle-checked) | team member, PM, admin |
   | `create_task`, `update_task_status` | yes | team member, PM, admin |

   Streamable HTTP with JSON responses (protocol 2025-06-18, also 2025-03-26 and 2024-11-05),
   written as a plain Django view, so there's no MCP SDK dependency.

## Settings page (`/settings/`)

* **Profile**: your own first name, last name, email.
* **Password**: moved here. The header's *Change password* link is now **Settings**.
  `/password/` still works and redirects here.
* **AI model** and **MCP access** (not shown to clients).

## Home lab

See `deploy/homelab/HOMELAB.md`. In short: `daphne` instead of `runserver`, data in a volume
(`ORION_DATA_DIR`), a real secret key, HTTPS/proxy settings for Tailscale, `/healthz`,
non-root container, `docker-compose.yml` with an optional Ollama service, a systemd unit for
running without Docker, and a backup script.

## Tests

`ai/tests/test_ai.py` adds 44 tests: pace, scope, fit, assignee and dependency logic; the
advisor with a fake model (invented people, loops and outside tasks are dropped; errors fall
back; the API key never goes into a prompt); settings (key encrypted and hidden, blank key
keeps the old one, clients see no AI sections); tokens (shown once, hashed, only revocable
by their owner); insights pages (permissions, cross-project task ids refused); and MCP
(auth, role-filtered tools, cycle and permission errors come back as tool errors, batches,
notifications). CI now runs the `ai` tests too.

## 5.1: the assistant features

All seven ideas from the 5.0 list, built the same way: Orion works out the facts (`ai/signals.py`),
a model only writes or ranks on top (`ai/assistant.py`), its answers are checked, nothing is saved
until a person presses a button, and every one works without a model.

| Feature | Where | Who | Without an AI model | With one |
|---|---|---|---|---|
| **Standup summary** | Standup → *Write summary* | team, PMs, admins | Orion's own message: stuck, critical-path slips, done, in progress, quiet people | Rewritten as at most 6 lines for the team chat, using only those facts |
| **Plan from a brief** | AI insights → *Plan from a brief* | PMs, admins | One task per line, durations read from "3d" / "2 weeks", order guessed from design → build → test → launch words | Full breakdown with durations, dependencies and a suggested person. Loops, bad names and non-members dropped |
| **Estimate accuracy** | AI insights → *Estimate accuracy* | PMs, admins | Each person's real days (first In progress → Complete) vs. estimate, last 90 days, biggest misses | (no model needed) |
| **Calibrated scope check** | AI insights → *Scope check* | PMs, admins | Once someone has 3 finished tasks, their remaining work is scaled by their ratio (clamped 0.5×–3×) | |
| **Early warnings** | AI insights → *Early warnings*, plus a banner on the schedule | PMs, admins | Overdue, blocked and late-starting tasks; the engine re-runs with each one finishing late to get the real push to the project end; who waits on it; who has time to help; where the project ends if all of them happen | *What should we do?* explains and suggests up to 3 actions |
| **Client update** | AI insights → *Client update* | PMs, admins | A plain draft: % done, finished, in progress, next, risks, expected end. No team names; bug tickets become a count | Friendlier wording from the same facts. You edit it, then *Post* puts it on the client's dashboard |
| **Describe a task** | Schedule → *Describe a task* | team, PMs, admins | "carol writes the release notes after the beta release, 2 days" → title *Write the release notes*, carol, waits for Beta release, starts the day after it ends | Reads freer wording; assignee and dependencies still checked against the project |
| **Gantt report triage** | Gantt → *Find likely causes* | PMs, admins | For each open report: tasks it names, dates it mentions, tasks pushed later by a dependency, end dates that moved just before the report | One-sentence explanation and fix per report |

New: `projects.ClientUpdate` (migration `0004`), shown as *Updates from the team* on the client dashboard.

New MCP tools: `standup_summary`, `estimate_accuracy`, `slip_warnings`, `client_progress`,
`triage_gantt_reports` (read-only) and `post_client_update` (changes data; only after the user
approves the text). With `create_task` from 5.0, Claude can also break a brief into tasks itself.

Tests: `ai/tests/test_assistant.py`, 26 more (308 in the full suite).
