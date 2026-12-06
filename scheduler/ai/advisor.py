"""AI suggestions: Orion's facts (insights.py), explained and ranked by the user's model.

    suggest_assignees(task)       who should do this task, best fit first
    check_scope(project)          will the project fit before its deadline at the
                                  team's current pace? who's the bottleneck?
    check_new_project(...)        can these people take on N more task-days by a date?
    suggest_dependencies(project) "B probably needs A first", never a loop

Every method works without an AI model (Orion's own ranking and rules). When the
user has connected one in Settings, it re-ranks and explains, and whatever it
says is checked here: unknown people, tasks outside the project, loops and
duplicates are dropped. Applying a suggestion goes through TaskService like any
other change, so the same permission and cycle checks run again.

Permissions (accounts.services.ROLE_FEATURES):
    ai_dependencies  team members, PMs, admins (same people who edit dependencies)
    ai_planning      PMs and admins: assignee picks, scope and capacity checks
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date

from accounts.services import RoleService
from common.errors import DomainError, InvalidProject, NotAllowed
from projects.access import ProjectAccess
from projects.models import Project

from . import crypto, insights, llm, signals
from .models import AIModelConfig

SYSTEM = (
    "You help a project manager at a small agency staff and schedule projects in Orion. "
    "You are given facts Orion computed from real data. Only use the people and tasks you are "
    "given, refer to them by their ids, never invent new ones, and keep each reason to one "
    "short sentence a manager can act on."
)


class AIUnavailable(DomainError):
    pass


def model_for(user) -> llm.ModelConfig:
    """The user's own model from Settings, else the server's default (ORION_AI_* env), else none."""
    try:
        c = user.ai_model
        conf = llm.ModelConfig(provider=c.provider, model=c.model, base_url=c.base_url,
                               key=crypto.decrypt(c.api_key_encrypted), source="user")
        if conf.ready:
            return conf
    except AIModelConfig.DoesNotExist:
        pass
    return llm.ModelConfig(provider=os.environ.get("ORION_AI_PROVIDER", ""),
                           model=os.environ.get("ORION_AI_MODEL", ""),
                           base_url=os.environ.get("ORION_AI_BASE_URL", ""),
                           key=os.environ.get("ORION_AI_API_KEY", ""), source="server")


@dataclass
class Advice:
    """What a page or MCP tool shows: the facts plus what the model added, if anything."""
    data: object
    ai_used: bool = False
    ai_note: str = ""            # why the model wasn't used, or what went wrong
    summary: str = ""
    actions: list[str] = field(default_factory=list)
    summary_end: tuple | None = None   # (planned end, end if every warning comes true)


class AdvisorService:
    def __init__(self, task_service=None, roles: RoleService | None = None,
                 access: ProjectAccess | None = None, ask=llm.ask):
        if task_service is None:
            from tasks.container import task_service as make
            task_service = make()
        self._tasks = task_service
        self._roles = roles or RoleService()
        self._access = access or ProjectAccess(self._roles)
        self._ask = ask  # swapped for a fake in tests

    # ---- permissions --------------------------------------------------
    def can(self, user, feature: str) -> bool:
        return self._roles.can(user, feature)

    def can_plan(self, user) -> bool:
        return self._roles.can(user, "ai_planning")

    def can_suggest_dependencies(self, user) -> bool:
        return self._roles.can(user, "ai_dependencies")

    def _require(self, user, feature, msg):
        if not self._roles.can(user, feature):
            raise NotAllowed(msg)

    def project(self, user, project_id: int) -> Project:
        return self._tasks.get_project(user, project_id)

    def schedule(self, user, project_id: int):
        return self._tasks.list_schedule(user, project_id)

    def get_task_in(self, user, project_id: int, task_id: int):
        """A task, checking it belongs to the project the page is about."""
        task = self._tasks.get_task(user, task_id)
        if task.project_id != project_id:
            raise InvalidProject("That task isn't in this project")
        return task

    def _project(self, user, project_id):
        self._access.require_member(user, project_id)
        return self._access.get_project(project_id)

    # ---- model calls --------------------------------------------------
    def _model(self, user, use_ai: bool):
        if not use_ai:
            return None, "Orion's own ranking (AI turned off for this request)."
        conf = model_for(user)
        if not conf.ready:
            return None, "No AI model connected, so this is Orion's own ranking. Add one in Settings."
        return conf, ""

    def _call(self, conf, prompt, schema, tool):
        try:
            return self._ask(conf, SYSTEM, prompt, schema, tool), ""
        except llm.LLMError as e:
            return None, f"The AI model couldn't help this time ({e}), so this is Orion's own ranking."

    # ---- assignees ----------------------------------------------------
    ASSIGN_SCHEMA = {"type": "object", "properties": {
        "ranking": {"type": "array", "items": {"type": "object", "properties": {
            "user_id": {"type": "integer"}, "reason": {"type": "string"}},
            "required": ["user_id", "reason"]}},
        "summary": {"type": "string"}}, "required": ["ranking", "summary"]}

    def suggest_assignees(self, user, task_id: int, use_ai: bool = True) -> Advice:
        self._require(user, "ai_planning", "Only project managers and admins get staffing suggestions")
        task = self._tasks.get_task(user, task_id)
        cands = insights.assignee_candidates(task, self._tasks.assignable_members(task.project_id))
        advice = Advice(data={"task": task, "candidates": cands})
        conf, advice.ai_note = self._model(user, use_ai)
        eligible = [c for c in cands if not c.excluded]
        if not conf or not eligible:
            return advice
        prompt = ("Rank who should be assigned this task. Prefer people who have done similar "
                  "work and have time; don't overload anyone.\n\nTask:\n" + json.dumps({
                      "id": task.pk, "title": task.title, "description": task.description,
                      "duration_days": task.duration_days, "on_critical_path": task.is_critical,
                      "current_assignee_id": task.assignee_id}) +
                  "\n\nCandidates (Orion's score is 0-100):\n" +
                  json.dumps([c.as_dict() for c in eligible], default=str))
        raw, err = self._call(conf, prompt, self.ASSIGN_SCHEMA, "rank_assignees")
        if raw is None:
            advice.ai_note = err
            return advice
        by_id, order = {c.user.pk: c for c in eligible}, []
        for item in raw.get("ranking") or []:
            try:
                uid = int(item.get("user_id"))
            except (TypeError, ValueError, AttributeError):
                continue
            if uid in by_id and by_id[uid] not in order:
                by_id[uid].ai_reason = str(item.get("reason") or "")[:300]
                order.append(by_id[uid])
        if not order:
            advice.ai_note = "The AI model's answer didn't name anyone on the project, so this is Orion's own ranking."
            return advice
        rest = [c for c in cands if c not in order]
        advice.data["candidates"] = order + rest
        advice.ai_used, advice.summary = True, str(raw.get("summary") or "")[:600]
        return advice

    def assign(self, user, task_id: int, assignee_id: int):
        self._require(user, "ai_planning", "Only project managers and admins can assign from suggestions")
        return self._tasks.reassign(user, task_id, assignee_id)

    # ---- scope --------------------------------------------------------
    SCOPE_SCHEMA = {"type": "object", "properties": {
        "summary": {"type": "string"},
        "actions": {"type": "array", "items": {"type": "string"}}},
        "required": ["summary", "actions"]}

    def check_scope(self, user, project_id: int, use_ai: bool = True) -> Advice:
        self._require(user, "ai_planning", "Only project managers and admins can check scope")
        project = self._project(user, project_id)
        tasks = self._tasks.list_schedule(user, project_id)
        members = self._tasks.assignable_members(project_id)
        report = insights.scope_check(project, members, tasks, ratio=signals.ratios(members))
        advice = Advice(data=report)
        conf, advice.ai_note = self._model(user, use_ai)
        if not conf or report.verdict == "done":
            return advice
        open_tasks = [{"id": t.pk, "title": t.title, "status": t.status, "days": t.duration_days,
                       "assignee": t.assignee.username if t.assignee else None,
                       "critical": t.is_critical, "slack_days": t.slack_days}
                      for t in tasks if t.status != "complete"]
        prompt = ("Orion's scope check for this project is below. The verdict is fixed; explain it in "
                  "two sentences, then give up to 4 concrete actions (move named tasks between named "
                  "people, cut or defer named tasks, or move the deadline) that would keep it within "
                  "scope, or keep it comfortable if it already is.\n\nScope check:\n" +
                  json.dumps(report.as_dict(), default=str) + "\n\nOpen tasks:\n" + json.dumps(open_tasks))
        raw, err = self._call(conf, prompt, self.SCOPE_SCHEMA, "explain_scope")
        if raw is None:
            advice.ai_note = err.replace("Orion's own ranking", "Orion's own check")
            return advice
        advice.ai_used = True
        advice.summary = str(raw.get("summary") or "")[:800]
        advice.actions = [str(a)[:300] for a in (raw.get("actions") or [])[:4] if str(a).strip()]
        return advice

    def set_deadline(self, user, project_id: int, deadline: date | None) -> Project:
        self._require(user, "ai_planning", "Only project managers and admins can set a deadline")
        project = self._project(user, project_id)
        if deadline and deadline < project.start_date:
            raise InvalidProject("The deadline can't be before the project starts")
        project.deadline = deadline
        project.save(update_fields=["deadline"])
        return project

    def check_new_project(self, user, work_days: float, start: date, deadline: date,
                          member_ids: list[int] | None = None) -> Advice:
        self._require(user, "ai_planning", "Only project managers and admins can check capacity")
        if work_days <= 0:
            raise InvalidProject("Estimate the work as a number of task-days above 0")
        if deadline < start:
            raise InvalidProject("The deadline can't be before the start")
        staff = insights.all_staff()
        if member_ids:
            wanted = set(member_ids)
            staff = [u for u in staff if u.pk in wanted]
            if len(staff) != len(wanted):
                raise InvalidProject("Some of the chosen people don't exist or can't take work")
        return Advice(data=insights.new_project_fit(staff, work_days, start, deadline))

    def team_workload(self, user, project_id: int | None = None) -> list[insights.MemberLoad]:
        self._require(user, "ai_planning", "Only project managers and admins can see team workload")
        if project_id is not None:
            self._project(user, project_id)
            return insights.member_loads(self._tasks.assignable_members(project_id), project_id)
        return insights.member_loads(insights.all_staff())

    # ---- dependencies -------------------------------------------------
    DEPS_SCHEMA = {"type": "object", "properties": {
        "dependencies": {"type": "array", "items": {"type": "object", "properties": {
            "task_id": {"type": "integer"}, "depends_on_id": {"type": "integer"},
            "reason": {"type": "string"}}, "required": ["task_id", "depends_on_id", "reason"]}}},
        "required": ["dependencies"]}

    def suggest_dependencies(self, user, project_id: int, use_ai: bool = True) -> Advice:
        self._require(user, "ai_dependencies", "Your role can't edit dependencies")
        self._project(user, project_id)
        tasks = self._tasks.list_schedule(user, project_id)
        found = insights.dependency_candidates(tasks)
        advice = Advice(data=found)
        conf, advice.ai_note = self._model(user, use_ai)
        if not conf or len(tasks) < 2:
            return advice
        listing = [{"id": t.pk, "title": t.title, "description": t.description[:200],
                    "planned_start": str(t.planned_start), "days": t.duration_days, "status": t.status,
                    "depends_on": [d.pk for d in t.depends_on.all()]} for t in tasks]
        prompt = ("Which tasks in this project can't really start until another one is finished, "
                  "but don't have that dependency yet? Only list ones you're fairly sure about, "
                  "at most 10. task_id depends on depends_on_id.\n\nTasks:\n" + json.dumps(listing) +
                  "\n\nOrion's own guesses (keep the good ones):\n" +
                  json.dumps([s.as_dict() for s in found]))
        raw, err = self._call(conf, prompt, self.DEPS_SCHEMA, "suggest_dependencies")
        if raw is None:
            advice.ai_note = err.replace("ranking", "suggestions")
            return advice
        by_id, graph, out = {t.pk: t for t in tasks}, insights.DepGraph(tasks), []
        for item in (raw.get("dependencies") or [])[:15]:
            try:
                a, b = int(item.get("task_id")), int(item.get("depends_on_id"))
            except (TypeError, ValueError, AttributeError):
                continue
            if a in by_id and b in by_id and graph.check(a, b) is None:
                graph.add(a, b)
                out.append(insights.DepSuggestion(task=by_id[a], depends_on=by_id[b], source="ai",
                                                  reason=str(item.get("reason") or "")[:300]))
        for s in found:  # Orion's own that the model didn't repeat, if still valid
            if graph.check(s.task.pk, s.depends_on.pk) is None:
                graph.add(s.task.pk, s.depends_on.pk)
                out.append(s)
        advice.data, advice.ai_used = out[:15], True
        return advice

    def add_dependency(self, user, task_id: int, depends_on_id: int):
        self._require(user, "ai_dependencies", "Your role can't edit dependencies")
        task = self._tasks.get_task(user, task_id)
        current = [d.pk for d in task.depends_on.all()]
        if depends_on_id in current:
            return task
        return self._tasks.set_dependencies(user, task_id, current + [depends_on_id])
