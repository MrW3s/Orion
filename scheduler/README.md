# Task Scheduler Backend (Sprint 1, now Orion 5.0)

> **Orion 5.0/5.1:** AI suggestions and assistant features, an MCP server, a settings page and home-lab hosting.
> See `../docs/V5_CHANGES.md` and `../deploy/homelab/HOMELAB.md`.

Django backend for a project-management tool for small agencies: team members add tasks,
a dependency-graph engine schedules them, and status changes appear live for the team.
Clients and team members follow progress on a Gantt chart.

See **ARCHITECTURE.md** for the design, module responsibilities, and coupling/cohesion rationale.

## Run it

Run these from the `scheduler/` folder, one line at a time. Copy only the command itself:
in a PyCharm run configuration, anything after it (such as a `#` comment) is passed to the
command as extra arguments.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

* On Windows, activate with `.venv\Scripts\activate`.
* `createsuperuser` makes the first admin, who can add users at `/users/` and create projects at `/projects/new/`.
  Forgot a password? `python manage.py changepassword <username>`.
* `runserver` serves HTTP and WebSockets (via daphne) on http://127.0.0.1:8000/. If it says
  *Address already in use*, a server is already running: use it, or stop it with Ctrl+C first.
* After pulling new code, run `python manage.py migrate` again.

Tests (257 backend, including one end-to-end browser test, plus 24 frontend component tests):

```bash
python manage.py test accounts projects scheduling tasks clients common
python manage.py test tasks.test_status_dashboard   # just User Story 2's 14 tests (TC2-01 to TC2-14)
npm install && npm test        # frontend component tests: node --test + jsdom (Node 20+)
```

The end-to-end test (`tasks/test_e2e_standup.py`) drives Chromium with Playwright. It's skipped
unless the dev-only tools are installed:

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium
```

### Demo data for the standup page

```bash
python manage.py seed_standup_demo           # add --reset to rebuild it
```

Creates **Mobile App Launch (demo)** with users `sam` (project manager), `alice`, `bob`, `carol` and
`dan` (password `orion-demo` for any it creates), 18 tasks with dependencies, bugs, blockers and
activity over the last working days. Log in as `sam` and open `/projects/{id}/standup/`.
It only touches the demo project; existing users keep their passwords.

## API

| Method | URL | Story |
|---|---|---|
| GET | `/api/projects/{id}/tasks/` | view schedule |
| POST | `/api/projects/{id}/tasks/` | 1: add task `{title, start_date, end_date, depends_on_ids, assignee_id, description}` (title and both dates required) |
| PATCH | `/api/tasks/{id}/status/` | 2: `{status: "todo" \| "in_progress" \| "complete"}`. Only the task's assignee, a project manager or an admin (403 otherwise); every change is logged |
| GET | `/api/projects/{id}/risk/` | PM: task ordering, critical path and project end (project managers and admins) |
| PUT | `/api/tasks/{id}/dependencies/` | PM: `{depends_on_ids}` replaces a task's dependencies; a cycle is rejected (400) and nothing changes |
| POST | `/api/tasks/{id}/block/` | standup: `{reason}` marks a task blocked (it keeps the date it was first blocked) |
| DELETE | `/api/tasks/{id}/block/` | standup: unblock |
| PATCH | `/api/tasks/{id}/assignee/` | standup: `{assignee_id}` (or `null`) reassigns a task |
| GET | `/api/projects/{id}/standup/` | standup: everything the standup page shows. `?window=since_last` (default) `\| today \| 24h \| custom&from=YYYY-MM-DD&to=YYYY-MM-DD`; `&sections=tiles,people,...` returns only those (used by Retry). Bad window: 400 |
| PUT | `/api/projects/{id}/standup/order/` | standup: `{user_ids}` saves the cards' speaking order for the project |
| WS | `/ws/projects/{id}/` | live events: `schedule.changed`, `task.status_changed`, `task.changed`, `gantt.reported` |

`POST /api/projects/{id}/tasks/` also takes `kind: "task" | "bug"` (default `task`).

Clients aren't project members, so every endpoint here returns 403 for them; they use `/dashboard/` instead.

## Pages

Open http://127.0.0.1:8000/ and log in.

| URL | Who | What |
|---|---|---|
| `/login/` | anyone | log in |
| `/` | any user | your role, what it lets you access, your projects (clients go to `/dashboard/`) |
| `/users/` | admins only | story 4: change any user's role (team member / project manager / administrator / client), and add new users with a password and role |
| `/employees/` | admins + project managers | sprint 2 story 3: search employees by name or email, and filter by role, department and availability (`?q=&role=&department=&availability=`). Shows "No employees found" when nothing matches. Clients aren't listed |
| `/users/<id>/details/` | admins only | set an employee's name, email, department and availability (what `/employees/` searches and filters on) |
| `/settings/` | any user | **v5:** your profile (name, email) and password; team members, PMs and admins also connect their own AI model (provider, model, API key, stored encrypted) and make MCP access tokens. `/password/` redirects here |
| `/projects/{id}/insights/` | project members | **v5:** AI insights, opened with the **AI insights** button on the schedule. PMs and admins: scope check (is the work left within scope at the team's current pace?), set the deadline, and "Who should do it?" for any open task, with one-click Assign. Everyone on the team: missing dependency suggestions with one-click Add. See `../docs/V5_CHANGES.md` |
| `/projects/{id}/standup/summary/` | project members (not clients) | **v5.1:** a standup message for the team chat (*Write summary* on the standup page) |
| `/projects/{id}/plan/` | project managers, admins | **v5.1:** paste a client brief, get draft tasks with durations and dependencies, tick the ones to add |
| `/projects/{id}/client-update/` | project managers, admins | **v5.1:** a draft progress update for the project's client; edit and post it to their dashboard |
| `/projects/{id}/describe-task/` | project members (POST) | **v5.1:** "Describe a task" on the schedule fills in the Add task form from a sentence |
| `/insights/capacity/` | project managers, admins | **v5:** can the team (or chosen people) take on N more task-days by a date without overcommitting? |
| `/mcp` | MCP clients with a token | **v5:** Orion's MCP server for Claude Desktop, Claude Code and other AI clients. They act as the token's owner with that person's permissions |
| `/healthz` | anyone | **v5:** health check for Docker / uptime monitors |
| `/projects/new/` | project managers, admins | create a project and pick its members (you're added automatically; clients can't be members) |
| `/projects/` | admins only | every project, and which client owns it (pick a user with the Client role, or no owner) |
| `/dashboard/` | clients | client dashboard: goes straight to your project, or lists them if you own several |
| `/dashboard/{id}/` | the project's owner | view-only progress (% complete, each task's name, status and dates), the project's **Gantt chart**, and "Notes for the team". Internal details (assignees, descriptions, dependencies, slack, team members) are never shown, on the chart either. Below the chart, "Does something look wrong?" reports it to the scrum master. A project you don't own says it's out of scope for your permissions and takes you to yours |
| `/projects/{id}/` | project members | story 1: the schedule, plus a form to add a task (name, start date, end date, assignee, type: task or bug, dependencies). "Update a task" changes a task's status, assignee, or blocked state (with a reason); every change is written to the activity log the standup page reads. Updates live when anyone changes the project. Below it, "Edit dependencies" changes what a task depends on; a circular dependency is flagged and nothing changes. Project managers and admins also see each task's slack, with critical tasks marked, and how many Gantt chart reports are open. If the project has an owner, "Notes from the client" lists the notes they've left |
| `/projects/{id}/dashboard/` | project managers and admins on the project | User Story 2: opened with **Status dashboard** on the schedule. Tiles for Not Started, In Progress, Complete, Overdue (end date before today and not Complete) and percent complete; the 10 newest status changes, newest first; a card per assignee plus Unassigned; and a form to change any task's status (posts to `/tasks/{id}/status/`). Team members get 403 and clients go to their own dashboard |
| `/projects/{id}/standup/` | project members | standup story: opened with the **Standup** button on the schedule. One page for the daily standup: a project selector, the time window (since last standup, today, last 24 hours or a custom range; all kept in the URL), six summary tiles with the change against the previous window (click one to filter the task list), an activity timeline, a card per person (drag or ↑ ↓ to reorder; **Next speaker** highlights the next one), schedule health (critical path, slips, what moved downstream) and every blocked task, oldest first. Refreshes every minute; **Present** hides the menu and enlarges the text |
| `/projects/{id}/gantt/` | project members | Gantt story: opened with the **Gantt chart** button on the schedule. One bar per task, in dependency order, with its name, assignee, status and dates, and a line for today; your own tasks are marked. Read-only, and it redraws live when the project changes. Below it, anyone can report that the chart looks wrong; project managers and admins (the scrum master) see the open reports there and mark them resolved |

### Roles

| Role | Can |
|---|---|
| Client | on their own dashboard: follow the progress and Gantt chart of the projects they own, leave notes for the team, and report a chart that looks wrong. Never sees the team's pages, can't change anything and can't be assigned tasks |
| Team member | view the schedule and Gantt chart of their projects, add tasks, edit dependencies, change the status of (and reassign) tasks assigned to them, report a chart that looks wrong |
| Project manager | everything a team member can, plus change the status of any task, open the status dashboard, create projects, see slack and the critical path, and read and resolve Gantt chart reports (acts as the scrum master) |
| Administrator | everything except the client dashboard, plus manage users and roles and set project owners |

Superusers are always administrators. Non-admins who open `/users/` or try to change a role get "Access denied" (403).
Clients who open a team page for a project (`/projects/{id}/` or `/projects/{id}/gantt/`) are sent to their own dashboard instead.
The exact feature list per role is `ROLE_FEATURES` in `accounts/services.py`; the table at `/users/` shows it.

To try the Gantt story as a client: an admin adds a user with the **Client** role at `/users/`,
makes them a project's owner at `/projects/`, and the client logs in; they land on that project's dashboard.

A task's start date is the earliest it can start. If a task it depends on isn't finished by then,
the engine moves it later (keeping its length) and the schedule says so.

## Layout

```
config/          settings, urls, asgi (HTTP + WebSocket routing)
accounts/        roles (story 4): Profile model, RoleService (who can use what), login/home/manage-users pages
common/          domain errors + HTTP error mapping
projects/        Project + ClientNote models, membership and owner rules (access.py), New project + Projects pages
clients/         client dashboard: what a client may see (services.py), progress + notes pages
scheduling/      pure-Python engine: graph.py, scheduler.py, critical_path.py   (no Django)
tasks/           models, repository, services, serializers, views, container; pages + forms (schedule,
                 Gantt and standup pages); gantt.py lays out the chart's bars; standup.py (window and
                 grouping rules) + standup_service.py (the standup page's data); static/tasks/standup.js;
                 management/commands/seed_standup_demo.py
frontend_tests/  component tests for standup.js (npm test)
notifications/   events, publisher (interface + Channels impl), WebSocket consumer
```
