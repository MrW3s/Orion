# Orion demo: Harbor & Pine Studio

A fictional design-and-dev agency with five projects, eleven staff, three clients and six
weeks of history, so every feature has something real to show.

## Start it

| Where | How |
|---|---|
| Windows laptop | Double-click `start_demo.bat` (needs Python, the `py` command). Opens http://localhost:8000 |
| Linux / home lab without Docker | `./start_demo.sh` |
| Home lab with Docker | `ORION_SEED_DEMO=1` in `.env`, then `docker compose up -d --build` |
| Any existing install | `python manage.py seed_demo_agency --reset` |

The scripts rebuild the demo each time, so dates always line up with today. They use their own
`demo-data` folder and never touch your real database. `--reset` only deletes the five
`(demo)` projects. The command also prints an **MCP token for sam** and the brief to paste in step 4.

**Password for everyone: `orion-demo`**

| Login | Role | Who they are |
|---|---|---|
| `maya` | Administrator | Operations: users, roles, which client owns which project |
| `sam` | Project manager | Runs Mobile App Launch and Northwind |
| `priya` | Project manager | Runs Bluefin and the Acme spring campaign |
| `alice`, `bob`, `hana` | Team member, Engineering | Hana joined last week (little history) |
| `dan` | Team member, Engineering | **Limited** availability (half time) |
| `carol`, `elena` | Team member, Design | Carol's tasks usually run about 50% over |
| `felix` | Team member, Content | Usually finishes early |
| `gus` | Team member, QA | **Unavailable** (on leave), but still has Northwind work assigned |
| `acme`, `bluefin`, `northwind` | Client | Each sees only their own projects |

| Project | State | Shows |
|---|---|---|
| Mobile App Launch (demo) | Sprint in progress, deadline in 5 days | Standup, blockers, Gantt report, client update, early warnings |
| Bluefin Coffee website (demo) | Healthy, finishes 3 weeks early | Within scope, missing dependencies, staffing picks |
| Northwind patient portal (demo) | Overloaded | Out of scope, bottlenecks, blocked EHR integration, overdue critical work |
| Acme spring campaign (demo) | Signed, nothing planned yet | Plan from a brief |
| Harbor internal tools (demo) | Finished work from the last 6 weeks | Where everyone's pace and estimate accuracy come from |

## A 15-minute walkthrough

### 1. The basics (log in as `sam`)
1. **Home** lists your projects. **Check team capacity** is here too.
2. Open **Mobile App Launch (demo)**. You'll see:
   - the schedule: dependencies, slack, and critical tasks marked;
   - a red banner saying some tasks will push the end date back;
   - a Gantt report waiting for you.
3. **Status dashboard** (User Story 2): the project's progress, status breakdown and overdue work at a glance.
4. **Gantt chart**: bars in dependency order with the critical path outlined. Under *Reports
   about this chart*, press **Find likely causes**. Acme says the beta is a week late, and Orion
   points at *Beta release*, which waits for *Checkout screen* and moved from its planned date.
5. **Standup**: tiles, the activity timeline, a card per person and the blockers. Press **Write
   summary** for a message to paste in the team chat (what's stuck, what slipped, who's been quiet).

### 2. AI insights on a project in trouble (`sam`, Northwind patient portal)
Open the project → **AI insights**.
- **Early warnings**: the booking API is overdue and pushes the launch about 11 days. The EHR
  integration has been blocked on Northwind IT for 6 days. The table shows who waits on each
  task and who has time to help. The line at the top shows where the project ends if all of it
  happens.
- **Scope check**: **Out of scope**. Gus is on leave with work assigned, Dan is half time, and
  Hana is new and overloaded. Try moving the deadline with **Set deadline** and watch the verdict
  change.
- **Estimate accuracy**: Dan's tasks take about 17% longer than estimated, so the scope check
  scales his remaining work up.
- **Who should do it?** → *Security review (HIPAA)* (unassigned) → **Suggest people**. Assign
  with one click.

### 3. A healthy project (`priya`, Bluefin Coffee website)
- **Scope check**: **Within scope**, about three weeks to spare.
- **Missing dependencies** → **Find missing dependencies**. *Build menu page* should wait for
  *Design menu page*, and *Test online ordering flow* for *Build online ordering flow*. **Add**
  one and the schedule recalculates.
- **Who should do it?** → *Build store locator*: Bob (engineering, has built similar things) ranks
  first. *Design loyalty card page*: Carol and Elena.
- **Client update**: a draft with no team names. Edit it and **Post** it.
- Back on the schedule, **Describe a task**: type
  `elena designs the gift card page after the menu page design, 2 days` → the Add task form fills
  in (Elena, 2 days, waits for *Design menu page*). Check it and press **Add task**.

### 4. Plan from a brief (`priya`, Acme spring campaign)
The project is empty. **AI insights** → **Plan from a brief**, then paste:
```
Acme spring campaign: brief from the client call
- Campaign strategy and messaging (3 days)
- Design landing page (4 days)
- Write landing page copy 3d
- Build landing page 5d
- Design email templates 2d
- Build email templates 2d
- Test landing page and emails 2d
- Launch campaign
```
**Draft tasks** gives eight tasks with durations and an order (design → build → test → launch).
Untick one, rename another, and press **Add ticked tasks**. With an AI model connected, it also
breaks down a messy email-style brief and suggests who does what.

### 5. Can we take on more? (`sam` or `priya`)
Home → **Check team capacity**: `40` task-days, starting next Monday, due in 4 weeks. Then
tick only Dan and Hana and compare: it **overcommits** them.

### 6. The client's side (`acme`)
Acme sees only its two projects. Mobile App Launch shows:
- progress and its own Gantt chart, with no assignees or internal details;
- *Updates from the team*, including the one you posted in step 3 if it was for Acme;
- a place to leave notes and report that the chart looks wrong.

### 7. Admin (`maya`)
- **Manage users**: roles and the permission table.
- **Employees**: search and filter by department and availability. Gus is unavailable, Dan limited.
- **Projects**: which client owns which project.

### 8. Settings and AI (any staff login)
**Settings** (top right): profile, password, AI model and MCP access.
- **AI model**: add a key (Anthropic, OpenAI, Gemini, or Ollama with no key) → **Test connection**.
  Every page above then shows *Written/Drafted by your AI model*, and you get **Explain with AI**
  on the scope check and **What should we do? (AI)** on early warnings. Without a key, every
  feature still works using Orion's own logic.
- **MCP access**: make a token (or use the one the seed command printed for sam) and connect
  Claude:
  ```
  claude mcp add --transport http orion http://localhost:8000/mcp --header "Authorization: Bearer <token>"
  ```
  Then ask Claude things like *"Which Orion project is in the most trouble and what should Sam do
  about it?"* or *"Draft this week's update for Bluefin and post it once I approve."*

## What each feature reads from the demo data

| Feature | Data behind it |
|---|---|
| Pace, scope check, capacity | Internal tools: 6 weeks of finished tasks per person; availability on Employees |
| Estimate accuracy | Each finished task's first "In progress" and "Complete" (Carol +48%, Bob +23%, Felix −22%) |
| Early warnings | Overdue, blocked and late-starting tasks on Mobile and Northwind |
| Missing dependencies | Bluefin's menu and ordering tasks, added without dependencies |
| Staffing | Similar finished work (e.g. "Build invoices API" for "Build store locator") plus free time |
| Gantt triage | Acme's report on Mobile; Northwind's and Alice's reports on Northwind |
| Standup summary | Mobile's last two weeks of activity (from `seed_standup_demo`) |
| Client update | Mobile has one already posted; Bluefin and Northwind are ready for one |
