"""Orion 5.1 assistant features, on top of AdvisorService's model handling.

    standup_summary()      a short "what moved, what's stuck, who needs help" message
    estimate_accuracy()    how long each person's tasks really take vs. their estimates
    slip_warnings()        late / blocked / late-starting tasks and what they push back
    client_update_draft()  a progress note for the client, in client-safe words
    post_client_update()   ...which a person edits and posts to the client's dashboard
    describe_task()        "Bo builds the pricing page after design, 3 days" -> Add task fields
    plan_from_brief()      a client brief -> draft tasks with durations and dependencies
    add_plan()             ...the ones the PM keeps, added through TaskService
    triage_reports()       likely causes behind open "the chart looks wrong" reports

Same rules as advisor.py: Orion's facts first (signals.py), a model only writes or
ranks on top, everything it returns is checked, and each feature still works
without one. Nothing is saved without a person pressing a button.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from django.db import transaction

from common.errors import InvalidProject, InvalidTask, NotAllowed
from common.validation import check_name, check_text
from projects.models import ClientUpdate
from tasks.models import GanttReport, TaskKind
from tasks.services import NewTask

from . import signals
from .advisor import Advice, AdvisorService

UPDATE_MAX = 4000
BRIEF_MAX = 8000
TEXT_TASK_MAX = 500


class AssistantService(AdvisorService):
    # ---- helpers ------------------------------------------------------
    def _text_call(self, user, use_ai, prompt, tool, field="text", limit=2000):
        """Ask for one piece of text. Returns (text or None, ai_note)."""
        conf, note = self._model(user, use_ai)
        if not conf:
            return None, note.replace("ranking", "draft")
        raw, err = self._call(conf, prompt, {"type": "object", "properties": {field: {"type": "string"}},
                                             "required": [field]}, tool)
        if raw is None:
            return None, err.replace("ranking", "draft")
        text = str(raw.get(field) or "").strip()
        if not text:
            return None, "The AI model sent back an empty answer, so this is Orion's own draft."
        return text[:limit], ""

    def members_of(self, project_id):
        return self._tasks.assignable_members(project_id)

    # ---- standup summary ----------------------------------------------
    def standup_summary(self, user, project_id: int, window: str | None = None,
                        start: date | None = None, end: date | None = None, use_ai: bool = True) -> Advice:
        self._require(user, "connect_ai", "Your role can't use AI summaries")
        from tasks.container import standup_service
        data = standup_service().standup(user, project_id, window, start, end,
                                         sections=["people", "schedule_health", "blockers"])
        people = data.get("people") if isinstance(data.get("people"), list) else []
        health = data.get("schedule_health") if isinstance(data.get("schedule_health"), dict) else {}
        blockers = data.get("blockers") if isinstance(data.get("blockers"), list) else []
        facts = {
            "project": data["project"]["name"], "window": data["window"]["label"],
            "done": [{"task": c["title"], "who": p["name"]} for p in people for c in p["completed"]],
            "in_progress": [{"task": c["title"], "who": p["name"]} for p in people for c in p["in_progress"]],
            "blocked": [{"task": b["title"], "who": b["owner"], "working_days_blocked": b["days_blocked"],
                         "reason": b["reason"]} for b in blockers],
            "quiet": [p["name"] for p in people if not p["active"]],
            "project_end": str(health.get("project_end") or ""),
            "slipped_critical": [{"task": s["title"], "days": s["days"]} for s in health.get("slipped", [])],
        }
        text = self._standup_text(facts)
        prompt = ("Write a daily standup summary for the team's chat channel from these facts. At most "
                  "6 short lines, plain text, no headings or markdown. Lead with what's stuck and who "
                  "needs help, then what moved. Use only these facts.\n\n" + json.dumps(facts))
        ai_text, note = self._text_call(user, use_ai, prompt, "write_summary", "summary", 1200)
        return Advice(data={"facts": facts, "text": ai_text or text}, ai_used=bool(ai_text), ai_note=note)

    @staticmethod
    def _standup_text(f) -> str:
        label = f["window"][:1].lower() + f["window"][1:]
        lines = [f"Standup: {f['project']}, {label}"]
        if f["blocked"]:
            lines.append("Stuck: " + "; ".join(
                f"{b['task']} ({b['who'] or 'unassigned'}, {b['working_days_blocked']}d): {b['reason']}"
                for b in f["blocked"]))
        if f["slipped_critical"]:
            lines.append("Critical path slipped: " + ", ".join(
                f"{s['task']} +{s['days']}d" for s in f["slipped_critical"]))
        if f["done"]:
            lines.append("Done: " + ", ".join(f"{d['task']} ({d['who']})" for d in f["done"]))
        if f["in_progress"]:
            lines.append("In progress: " + ", ".join(f"{d['task']} ({d['who']})" for d in f["in_progress"]))
        if f["quiet"]:
            lines.append("No updates from: " + ", ".join(f["quiet"]))
        if f["project_end"]:
            d = date.fromisoformat(f["project_end"])
            lines.append(f"Project ends {d:%b} {d.day}.")
        if len(lines) == 1:
            lines.append("Nothing changed in this window.")
        return "\n".join(lines)

    # ---- estimates + slips --------------------------------------------
    def estimate_accuracy(self, user, project_id: int | None = None) -> list[signals.EstimateRow]:
        self._require(user, "ai_planning", "Only project managers and admins can see estimate accuracy")
        if project_id is not None:
            self._project(user, project_id)
            return signals.estimate_accuracy(self.members_of(project_id))
        from .insights import all_staff
        return signals.estimate_accuracy(all_staff())

    SLIP_SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"},
                                                     "actions": {"type": "array", "items": {"type": "string"}}},
                   "required": ["summary", "actions"]}

    def slip_warnings(self, user, project_id: int, use_ai: bool = False) -> Advice:
        self._require(user, "ai_planning", "Only project managers and admins see slip warnings")
        self._project(user, project_id)
        members = self.members_of(project_id)
        tasks = self._tasks.list_schedule(user, project_id)
        project = self.project(user, project_id)
        warnings = signals.slip_warnings(tasks, members, ratio=signals.ratios(members),
                                         project_start=project.start_date)
        advice = Advice(data=warnings)
        current = max((t.scheduled_end for t in tasks if t.scheduled_end), default=None)
        advice.summary_end = (current, signals.projected_end(tasks, warnings, project.start_date)
                              if warnings else current)
        if not use_ai or not warnings:
            return advice
        conf, advice.ai_note = self._model(user, use_ai)
        if not conf:
            return advice
        raw, err = self._call(conf, "These tasks are slipping. In two sentences say what it means for the "
                                    "project, then up to 3 concrete actions naming tasks and people (only "
                                    "the people listed as could_help or the assignee).\n\n"
                              + json.dumps([w.as_dict() for w in warnings]), self.SLIP_SCHEMA, "explain_slips")
        if raw is None:
            advice.ai_note = err.replace("ranking", "warnings")
            return advice
        advice.ai_used, advice.summary = True, str(raw.get("summary") or "")[:800]
        advice.actions = [str(a)[:300] for a in (raw.get("actions") or [])[:3] if str(a).strip()]
        return advice

    # ---- client updates -----------------------------------------------
    def client_update_draft(self, user, project_id: int, days: int = 7, use_ai: bool = True) -> Advice:
        self._require(user, "ai_planning", "Only project managers and admins write client updates")
        project = self._project(user, project_id)
        days = max(1, min(60, int(days)))
        tasks = self._tasks.list_schedule(user, project_id)
        facts = signals.progress_facts(project, tasks, days)
        prompt = ("Write a short, friendly progress update from an agency to its client, from these facts. "
                  "3 to 6 sentences, plain text. Don't name team members, don't mention internal problems "
                  "in detail, don't promise anything the facts don't support, and mention risks honestly "
                  "but calmly. Use only these facts.\n\n" + json.dumps(facts))
        ai_text, note = self._text_call(user, use_ai, prompt, "write_update", "text", UPDATE_MAX)
        return Advice(data={"facts": facts, "text": ai_text or signals.draft_client_update(facts)},
                      ai_used=bool(ai_text), ai_note=note)

    def post_client_update(self, user, project_id: int, text: str) -> ClientUpdate:
        self._require(user, "ai_planning", "Only project managers and admins post client updates")
        project = self._project(user, project_id)
        text = (text or "").strip()
        if not text:
            raise InvalidProject("Write the update first")
        if len(text) > UPDATE_MAX:
            raise InvalidProject(f"Keep the update under {UPDATE_MAX} characters")
        check_text(text, InvalidProject, "Update")
        if not project.owner_id:
            raise InvalidProject("This project has no client yet. An administrator sets one on the Projects page")
        return ClientUpdate.objects.create(project=project, author=user, text=text)

    # ---- describe a task ----------------------------------------------
    TASK_SCHEMA = {"type": "object", "properties": {
        "title": {"type": "string"}, "description": {"type": "string"},
        "duration_days": {"type": "integer"}, "start_date": {"type": ["string", "null"]},
        "assignee_username": {"type": ["string", "null"]},
        "depends_on_ids": {"type": "array", "items": {"type": "integer"}},
        "kind": {"type": "string", "enum": TaskKind.values}},
        "required": ["title", "duration_days", "depends_on_ids", "kind"]}

    def describe_task(self, user, project_id: int, text: str, use_ai: bool = True) -> Advice:
        """Fields for the Add task form. Never saves anything."""
        self._require(user, "connect_ai", "Your role can't use AI task entry")
        self._require(user, "add_task", "Your role can't add tasks")
        project = self._project(user, project_id)
        text = (text or "").strip()
        if not text:
            raise InvalidTask("Describe the task first")
        if len(text) > TEXT_TASK_MAX:
            raise InvalidTask(f"Keep the description under {TEXT_TASK_MAX} characters")
        members = self.members_of(project_id)
        tasks = self._tasks.list_schedule(user, project_id)
        fields = signals.parse_task_text(text, members, tasks, project.start_date)
        advice = Advice(data=fields)
        conf, advice.ai_note = self._model(user, use_ai)
        if not conf:
            advice.ai_note = "Filled in by Orion's simple reader. Check each field" + (
                ", or connect an AI model in Settings for better results." if use_ai else ".")
            return advice
        today = signals.today()
        prompt = (f"Turn the user's sentence into one task for the Add task form. Today is {today}. "
                  f"The project starts {project.start_date}. If it depends on tasks, list their ids. "
                  "Leave start_date null if the sentence doesn't say. Assignee must be one of the "
                  "members, or null.\n\nMembers: " +
                  json.dumps([u.get_username() for u in members]) + "\nExisting tasks: " +
                  json.dumps([{"id": t.pk, "title": t.title, "ends": str(t.scheduled_end)} for t in tasks]) +
                  "\n\nSentence: " + text)
        raw, err = self._call(conf, prompt, self.TASK_SCHEMA, "fill_task_form")
        if raw is None:
            advice.ai_note = err.replace("Orion's own ranking", "Orion's simple reader filled it in")
            return advice
        try:
            out = self._clean_task(raw, members, tasks, project.start_date, today)
        except (InvalidTask, TypeError, ValueError):
            advice.ai_note = "The AI model's answer didn't make sense, so Orion's simple reader filled it in."
            return advice
        advice.data, advice.ai_used, advice.ai_note = out, True, ""
        return advice

    @staticmethod
    def _clean_task(raw, members, tasks, project_start, today) -> dict:
        title = " ".join(str(raw.get("title") or "").split())[:200]
        if not title:
            raise InvalidTask("no title")
        check_name(title, InvalidTask)
        desc = str(raw.get("description") or "")[:2000]
        check_text(desc, InvalidTask, "Description")
        days = max(1, min(365, int(raw.get("duration_days") or 1)))
        names = {u.get_username(): u.pk for u in members}
        assignee = names.get(raw.get("assignee_username"))
        by_id = {t.pk: t for t in tasks}
        deps = [int(d) for d in (raw.get("depends_on_ids") or []) if str(d).lstrip("-").isdigit()
                and int(d) in by_id]
        try:
            start = date.fromisoformat(str(raw.get("start_date"))) if raw.get("start_date") else None
        except ValueError:
            start = None
        if start is None:
            ends = [by_id[d].scheduled_end for d in deps if by_id[d].scheduled_end]
            start = max(ends) + timedelta(days=1) if ends else today
        start = max(start, project_start)
        kind = raw.get("kind") if raw.get("kind") in TaskKind.values else TaskKind.TASK
        return {"title": title, "description": desc, "start_date": start,
                "end_date": start + timedelta(days=days - 1), "assignee_id": assignee,
                "depends_on_ids": sorted(set(deps)), "kind": kind}

    # ---- plan from a brief ----------------------------------------------
    PLAN_SCHEMA = {"type": "object", "properties": {"tasks": {"type": "array", "items": {
        "type": "object", "properties": {
            "key": {"type": "integer"}, "title": {"type": "string"}, "description": {"type": "string"},
            "duration_days": {"type": "integer"},
            "depends_on_keys": {"type": "array", "items": {"type": "integer"}},
            "assignee": {"type": ["string", "null"]}},
        "required": ["key", "title", "duration_days", "depends_on_keys"]}}},
        "required": ["tasks"]}

    def plan_from_brief(self, user, project_id: int, brief: str, start: date | None = None,
                        use_ai: bool = True) -> Advice:
        """Draft tasks for the PM to edit. Nothing is saved here."""
        self._require(user, "ai_planning", "Only project managers and admins can plan from a brief")
        self._require(user, "add_task", "Your role can't add tasks")
        project = self._project(user, project_id)
        brief = (brief or "").strip()
        if not brief:
            raise InvalidProject("Paste the brief first")
        if len(brief) > BRIEF_MAX:
            raise InvalidProject(f"Keep the brief under {BRIEF_MAX} characters")
        start = max(start or signals.today(), project.start_date)
        members = self.members_of(project_id)
        advice = Advice(data=[])
        conf, advice.ai_note = self._model(user, use_ai)
        rows = None
        if conf:
            existing = [t.title for t in self._tasks.list_schedule(user, project_id)]
            prompt = ("Break this client brief into the tasks a small agency team would schedule. Each task "
                      "takes 1-10 working days; give realistic durations, the keys of the tasks it can't start "
                      "before, and optionally the best member (by name) for it. At most "
                      f"{signals.MAX_PLAN_TASKS} tasks. Skip work that's already in the project.\n\n"
                      "Members: " + json.dumps([u.get_username() for u in members]) +
                      "\nAlready in the project: " + json.dumps(existing) + "\n\nBrief:\n" + brief)
            raw, err = self._call(conf, prompt, self.PLAN_SCHEMA, "draft_tasks")
            if raw is None:
                advice.ai_note = err.replace("Orion's own ranking", "one task per line of the brief")
            else:
                rows = self.clean_plan(raw.get("tasks") or [], members)
                if rows:
                    advice.ai_used = True
                else:
                    advice.ai_note = "The AI model's draft was empty, so here's one task per line of the brief."
        else:
            advice.ai_note = ("No AI model connected, so each line of the brief became a task, and Orion guessed "
                              "the order from words like design, build, test and launch. Connect a model in "
                              "Settings for a fuller plan.") if use_ai else ""
        if not rows:
            rows = signals.guess_plan_dependencies(signals.parse_brief_lines(brief))
            if not rows:
                raise InvalidProject("Couldn't find any tasks in the brief. Put each piece of work on its own line")
        advice.data = signals.lay_out_plan(rows, start)
        return advice

    @staticmethod
    def clean_plan(items, members) -> list[dict]:
        names = {u.get_username() for u in members}
        rows, keys = [], set()
        for item in items[:signals.MAX_PLAN_TASKS]:
            if not isinstance(item, dict):
                continue
            try:
                key = int(item.get("key"))
                days = max(1, min(365, int(item.get("duration_days") or 1)))
            except (TypeError, ValueError):
                continue
            title = " ".join(str(item.get("title") or "").split())[:200]
            desc = str(item.get("description") or "")[:1000]
            try:
                check_name(title, InvalidTask)
                check_text(desc, InvalidTask, "Description")
            except InvalidTask:
                continue
            if not title or key in keys:
                continue
            keys.add(key)
            deps = [int(d) for d in (item.get("depends_on_keys") or []) if isinstance(d, int)]
            rows.append({"key": key, "title": title, "description": desc, "duration_days": days,
                         "depends_on_keys": deps,
                         "assignee": item.get("assignee") if item.get("assignee") in names else None})
        for r in rows:
            r["depends_on_keys"] = [d for d in r["depends_on_keys"] if d in keys and d != r["key"]]
        return rows

    def add_plan(self, user, project_id: int, rows: list[dict], start: date):
        """Add the kept draft tasks, each after the kept tasks it waits for. All or nothing."""
        self._require(user, "ai_planning", "Only project managers and admins can plan from a brief")
        project = self._project(user, project_id)
        if not rows:
            raise InvalidProject("Tick at least one task to add")
        if len(rows) > signals.MAX_PLAN_TASKS:
            raise InvalidProject(f"Add at most {signals.MAX_PLAN_TASKS} tasks at once")
        keys = {r["key"] for r in rows}
        for r in rows:
            r["depends_on_keys"] = [d for d in r["depends_on_keys"] if d in keys]
        rows = signals.lay_out_plan(rows, max(start, project.start_date))
        names = {u.get_username(): u.pk for u in self.members_of(project_id)}
        created = {}
        with transaction.atomic():
            for r in sorted(rows, key=lambda r: (r["start_date"], r["key"])):
                task = self._tasks.add_task(user, project_id, NewTask(
                    title=r["title"], start_date=r["start_date"], end_date=r["end_date"],
                    description=r.get("description", ""), assignee_id=names.get(r.get("assignee")),
                    depends_on_ids=[created[d].pk for d in r["depends_on_keys"]]))
                created[r["key"]] = task
        return list(created.values())

    # ---- Gantt report triage ------------------------------------------
    TRIAGE_SCHEMA = {"type": "object", "properties": {"reports": {"type": "array", "items": {
        "type": "object", "properties": {"report_id": {"type": "integer"},
                                         "task_ids": {"type": "array", "items": {"type": "integer"}},
                                         "explanation": {"type": "string"}},
        "required": ["report_id", "task_ids", "explanation"]}}}, "required": ["reports"]}

    def triage_reports(self, user, project_id: int, use_ai: bool = True) -> Advice:
        """report id -> {"causes": [Cause], "explanation": str}"""
        self._require(user, "review_gantt_reports", "Only the scrum master can triage chart reports")
        self._project(user, project_id)
        reports = list(GanttReport.objects.filter(project_id=project_id, resolved_at__isnull=True))
        tasks = self._tasks.list_schedule(user, project_id)
        found = signals.triage_reports(reports, tasks)
        out = {r.pk: {"causes": found.get(r.pk, []), "explanation": ""} for r in reports}
        advice = Advice(data=out)
        if not reports:
            return advice
        conf, advice.ai_note = self._model(user, use_ai)
        if not conf:
            advice.ai_note = advice.ai_note.replace("ranking", "matching")
            return advice
        prompt = ("Team members and the client reported that the project's Gantt chart looks wrong. For each "
                  "report, pick the task ids most likely behind it and explain in one sentence what's going "
                  "on and what would fix it (often a dependency that pushes a task later than planned). "
                  "Orion's own guesses are included.\n\nReports: " +
                  json.dumps([{"report_id": r.pk, "message": r.message, "orion_guesses":
                               [c.as_dict() for c in found.get(r.pk, [])]} for r in reports]) +
                  "\n\nTasks: " + json.dumps([{"id": t.pk, "title": t.title, "planned_start": str(t.planned_start),
                                               "start": str(t.scheduled_start), "end": str(t.scheduled_end),
                                               "depends_on": [d.pk for d in t.depends_on.all()]} for t in tasks]))
        raw, err = self._call(conf, prompt, self.TRIAGE_SCHEMA, "triage_reports")
        if raw is None:
            advice.ai_note = err.replace("ranking", "matching")
            return advice
        by_id = {t.pk: t for t in tasks}
        for item in raw.get("reports") or []:
            try:
                rid = int(item.get("report_id"))
            except (TypeError, ValueError, AttributeError):
                continue
            if rid not in out:
                continue
            ids = [int(i) for i in (item.get("task_ids") or []) if isinstance(i, int) and i in by_id][:3]
            known = {c.task.pk: c for c in out[rid]["causes"]}
            out[rid]["causes"] = [known.get(i) or signals.Cause(by_id[i], 1.0, ["picked by the AI model"])
                                  for i in ids] or out[rid]["causes"]
            out[rid]["explanation"] = str(item.get("explanation") or "")[:500]
            advice.ai_used = True
        return advice
