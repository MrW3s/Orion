"""Orion's MCP server: plug any MCP-capable AI (Claude Desktop, Claude Code, ...) into Orion.

    POST /mcp      Model Context Protocol over "Streamable HTTP", JSON responses.
                   Authorization: Bearer <personal access token from Settings>

The AI client acts as the token's owner, with exactly that person's permissions:
a team member's client gets dependency tools, a PM's also gets staffing and scope
tools, and every change still goes through TaskService (membership, assignee and
cycle checks). The suggestion tools return Orion's facts and its own ranking; the
connected AI does the reasoning on top.

Only the parts of MCP that a tools-only server needs are here: initialize, ping,
tools/list, tools/call, and notifications (accepted with 202). No dependency on
an MCP SDK, so it runs inside Django like every other view.
"""
from __future__ import annotations

import json
from datetime import date

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from accounts.services import RoleService
from common.errors import DomainError
from projects.access import ProjectAccess
from tasks.models import TaskKind, TaskStatus
from tasks.services import NewTask

from .assistant import AssistantService
from . import signals
from .services import authenticate_token

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_INFO = {"name": "orion", "title": "Orion project scheduling", "version": "5.1"}
INSTRUCTIONS = (
    "Orion is a project management tool for small agencies with a dependency-scheduling engine. "
    "Start with list_projects, then get_project for task ids. Suggestion tools return Orion's "
    "computed facts (pace in task-days per week, open work, verdicts); reason over them, explain "
    "your recommendation to the user, and only call a changing tool (assign_task, add_dependency, "
    "create_task, update_task_status, set_project_deadline) after the user agrees."
)


class ToolError(Exception):
    pass


def _int(args, key, required=True):
    v = args.get(key)
    if v is None and not required:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ToolError(f"'{key}' must be a whole number") from None


def _date(args, key, required=True):
    v = args.get(key)
    if v in (None, "") and not required:
        return None
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise ToolError(f"'{key}' must be a date like 2027-01-31") from None


def _task_dict(t, show_assignee=True):
    return {"id": t.pk, "title": t.title, "description": t.description, "kind": t.kind,
            "status": t.status, "duration_days": t.duration_days,
            "planned_start": str(t.planned_start) if t.planned_start else None,
            "scheduled_start": str(t.scheduled_start) if t.scheduled_start else None,
            "scheduled_end": str(t.scheduled_end) if t.scheduled_end else None,
            "slack_days": t.slack_days, "critical": t.is_critical,
            "blocked": t.is_blocked, "blocked_reason": t.blocked_reason,
            "assignee": (t.assignee.username if t.assignee else None) if show_assignee else None,
            "depends_on_ids": [d.pk for d in t.depends_on.all()]}


class Tools:
    """Each tool: (feature needed, description, input schema, read-only?, handler)."""

    def __init__(self, user):
        from tasks.container import task_service
        self.user = user
        self.roles = RoleService()
        self.tasks = task_service()
        self.advisor = AssistantService(task_service=self.tasks, roles=self.roles)
        self.access = ProjectAccess(self.roles)

    def _username_to_id(self, project_id, username):
        if username in (None, ""):
            return None
        for u in self.tasks.assignable_members(project_id):
            if u.get_username() == username:
                return u.pk
        raise ToolError(f"{username} isn't someone who can be assigned work on this project")

    # ---- read tools -----------------------------------------------------
    def list_projects(self, args):
        return {"projects": [{"id": p.pk, "name": p.name, "start_date": str(p.start_date),
                              "deadline": str(p.deadline) if p.deadline else None,
                              "tasks": p.tasks.count(),
                              "open_tasks": p.tasks.exclude(status=TaskStatus.COMPLETE).count()}
                             for p in self.access.member_projects(self.user)]}

    def get_project(self, args):
        pid = _int(args, "project_id")
        project = self.tasks.get_project(self.user, pid)
        tasks = self.tasks.list_schedule(self.user, pid)
        return {"project": {"id": project.pk, "name": project.name, "start_date": str(project.start_date),
                            "deadline": str(project.deadline) if project.deadline else None},
                "members": [{"user_id": u.pk, "username": u.get_username()}
                            for u in self.tasks.assignable_members(pid)],
                "tasks": [_task_dict(t) for t in tasks]}

    def team_workload(self, args):
        pid = _int(args, "project_id", required=False)
        return {"unit": "task-days", "members": [m.as_dict() for m in self.advisor.team_workload(self.user, pid)]}

    def suggest_assignees(self, args):
        adv = self.advisor.suggest_assignees(self.user, _int(args, "task_id"), use_ai=False)
        t = adv.data["task"]
        return {"task": _task_dict(t), "candidates_best_first": [c.as_dict() for c in adv.data["candidates"]],
                "how_scored": "45% similar finished work, 40% free time, 15% availability; "
                              "unavailable people are excluded"}

    def check_project_scope(self, args):
        return self.advisor.check_scope(self.user, _int(args, "project_id"), use_ai=False).data.as_dict()

    def check_new_project_fit(self, args):
        try:
            work = float(args.get("work_task_days"))
        except (TypeError, ValueError):
            raise ToolError("'work_task_days' must be a number") from None
        ids = None
        names = args.get("usernames") or []
        if names:
            from django.contrib.auth import get_user_model
            found = dict(get_user_model().objects.filter(username__in=names).values_list("username", "pk"))
            missing = sorted(set(names) - set(found))
            if missing:
                raise ToolError(f"No such users: {', '.join(missing)}")
            ids = list(found.values())
        start = _date(args, "start_date", required=False) or date.today()
        return self.advisor.check_new_project(self.user, work, start, _date(args, "deadline"), ids).data.as_dict()

    def suggest_dependencies(self, args):
        adv = self.advisor.suggest_dependencies(self.user, _int(args, "project_id"), use_ai=False)
        return {"suggestions": [s.as_dict() for s in adv.data],
                "note": "Each is checked: no loops, nothing already implied. "
                        "You can also propose your own with add_dependency; Orion rejects loops."}

    # ---- v5.1 assistant tools ------------------------------------------------
    def standup_summary(self, args):
        adv = self.advisor.standup_summary(self.user, _int(args, "project_id"),
                                           args.get("window") or "since_last", use_ai=False)
        return {"facts": adv.data["facts"], "orion_draft": adv.data["text"]}

    def estimate_accuracy(self, args):
        rows = self.advisor.estimate_accuracy(self.user, _int(args, "project_id", required=False))
        return {"people": [r.as_dict() for r in rows],
                "note": f"From finished tasks in the last {signals.CALIBRATION_DAYS} days; a person's ratio "
                        f"is only used once they have {signals.MIN_SAMPLES}."}

    def slip_warnings(self, args):
        adv = self.advisor.slip_warnings(self.user, _int(args, "project_id"))
        return {"warnings": [w.as_dict() for w in adv.data]}

    def client_progress(self, args):
        adv = self.advisor.client_update_draft(self.user, _int(args, "project_id"),
                                               int(args.get("days") or 7), use_ai=False)
        return {"facts": adv.data["facts"], "orion_draft": adv.data["text"],
                "note": "Client-safe: no team names or internal reasons. Post with post_client_update "
                        "once the user approves the wording."}

    def post_client_update(self, args):
        u = self.advisor.post_client_update(self.user, _int(args, "project_id"), str(args.get("text") or ""))
        return {"ok": True, "update_id": u.pk, "posted_at": u.created_at.isoformat()}

    def triage_gantt_reports(self, args):
        adv = self.advisor.triage_reports(self.user, _int(args, "project_id"), use_ai=False)
        from tasks.models import GanttReport
        msgs = dict(GanttReport.objects.filter(pk__in=list(adv.data)).values_list("pk", "message"))
        return {"reports": [{"report_id": rid, "message": msgs.get(rid, ""),
                             "likely_causes": [c.as_dict() for c in v["causes"]]}
                            for rid, v in adv.data.items()]}

    # ---- changing tools ---------------------------------------------------
    def assign_task(self, args):
        tid = _int(args, "task_id")
        task = self.tasks.get_task(self.user, tid)
        task = self.advisor.assign(self.user, tid, self._username_to_id(task.project_id, args.get("username")))
        return {"ok": True, "task": _task_dict(task)}

    def add_dependency(self, args):
        task = self.advisor.add_dependency(self.user, _int(args, "task_id"), _int(args, "depends_on_id"))
        return {"ok": True, "task": _task_dict(task)}

    def create_task(self, args):
        pid = _int(args, "project_id")
        title = str(args.get("title") or "")
        kind = args.get("kind") or TaskKind.TASK
        deps = args.get("depends_on_ids") or []
        if not isinstance(deps, list):
            raise ToolError("'depends_on_ids' must be a list of task ids")
        new = NewTask(title=title, start_date=_date(args, "start_date"), end_date=_date(args, "end_date"),
                      description=str(args.get("description") or ""),
                      assignee_id=self._username_to_id(pid, args.get("assignee")),
                      depends_on_ids=[int(d) for d in deps], kind=kind)
        return {"ok": True, "task": _task_dict(self.tasks.add_task(self.user, pid, new))}

    def update_task_status(self, args):
        task = self.tasks.update_status(self.user, _int(args, "task_id"), str(args.get("status") or ""))
        return {"ok": True, "task": _task_dict(task)}

    def set_project_deadline(self, args):
        p = self.advisor.set_deadline(self.user, _int(args, "project_id"), _date(args, "deadline", required=False))
        return {"ok": True, "project_id": p.pk, "deadline": str(p.deadline) if p.deadline else None}


ID = {"type": "integer"}
DATE = {"type": "string", "description": "YYYY-MM-DD"}
TOOLS = {
    "list_projects": ("view_schedule", True, "The projects you're on, with deadlines and open task counts.",
                      {}, []),
    "get_project": ("view_schedule", True, "A project's members and every task: status, assignee, dates, "
                    "dependencies, slack and critical path.", {"project_id": ID}, ["project_id"]),
    "team_workload": ("ai_planning", True, "Each person's pace (task-days/week), open work across all "
                      "projects, and availability. Give project_id to limit it to that project's team.",
                      {"project_id": ID}, []),
    "suggest_assignees": ("ai_planning", True, "Who fits a task best: similar work they've finished, free "
                          "time, availability. Best first, with Orion's 0-100 score and reasons.",
                          {"task_id": ID}, ["task_id"]),
    "check_project_scope": ("ai_planning", True, "Is a project within scope for the team's current pace? "
                            "Verdict (within/tight/out), projected end vs deadline, bottleneck people.",
                            {"project_id": ID}, ["project_id"]),
    "check_new_project_fit": ("ai_planning", True, "Could the team (or the named people) take on a new "
                              "project of N task-days by a deadline without overcommitting?",
                              {"work_task_days": {"type": "number"}, "start_date": DATE, "deadline": DATE,
                               "usernames": {"type": "array", "items": {"type": "string"}}},
                              ["work_task_days", "deadline"]),
    "suggest_dependencies": ("ai_dependencies", True, "Likely missing dependencies in a project "
                             "(\"B needs A first\"). None of them loop or duplicate existing ones.",
                             {"project_id": ID}, ["project_id"]),
    "standup_summary": ("connect_ai", True, "Facts for a daily standup message (done, in progress, blocked, "
                        "critical-path slips, quiet people) plus Orion's own draft. window: since_last, today, "
                        "24h.", {"project_id": ID, "window": {"type": "string"}}, ["project_id"]),
    "estimate_accuracy": ("ai_planning", True, "How long each person's tasks really take compared with the "
                          "estimate (actual/estimate ratio, worst misses).", {"project_id": ID}, []),
    "slip_warnings": ("ai_planning", True, "Tasks that are overdue, blocked or starting late: how far each "
                      "pushes its dependents and the project end, and who has time to help.",
                      {"project_id": ID}, ["project_id"]),
    "client_progress": ("ai_planning", True, "Client-safe progress facts and Orion's draft update for the "
                        "project's client.", {"project_id": ID, "days": {"type": "integer"}}, ["project_id"]),
    "triage_gantt_reports": ("review_gantt_reports", True, "Open 'the Gantt chart looks wrong' reports and the "
                             "tasks most likely behind each.", {"project_id": ID}, ["project_id"]),
    "post_client_update": ("ai_planning", False, "Post a progress update to the client's dashboard. Only after "
                           "the user approved the exact text.", {"project_id": ID, "text": {"type": "string"}},
                           ["project_id", "text"]),
    "assign_task": ("ai_planning", False, "Assign a task to a project member (username), or unassign "
                    "with username null.", {"task_id": ID, "username": {"type": ["string", "null"]}},
                    ["task_id", "username"]),
    "add_dependency": ("ai_dependencies", False, "Make task_id wait for depends_on_id. Rejected if it "
                       "would create a loop; the schedule is recalculated.",
                       {"task_id": ID, "depends_on_id": ID}, ["task_id", "depends_on_id"]),
    "create_task": ("add_task", False, "Add a task to a project. end_date is inclusive.",
                    {"project_id": ID, "title": {"type": "string"}, "start_date": DATE, "end_date": DATE,
                     "description": {"type": "string"}, "assignee": {"type": "string"},
                     "depends_on_ids": {"type": "array", "items": ID},
                     "kind": {"type": "string", "enum": TaskKind.values}},
                    ["project_id", "title", "start_date", "end_date"]),
    "update_task_status": ("update_status", False, "Set a task's status.",
                           {"task_id": ID, "status": {"type": "string", "enum": TaskStatus.values}},
                           ["task_id", "status"]),
    "set_project_deadline": ("ai_planning", False, "Set (or clear with null) the date a project is due.",
                             {"project_id": ID, "deadline": {"type": ["string", "null"]}},
                             ["project_id", "deadline"]),
}


def tool_list(user):
    roles = RoleService()
    out = []
    for name, (feature, read_only, desc, props, required) in TOOLS.items():
        if roles.can(user, feature):
            out.append({"name": name, "description": desc,
                        "inputSchema": {"type": "object", "properties": props, "required": required},
                        "annotations": {"readOnlyHint": read_only, "destructiveHint": False,
                                        "openWorldHint": False}})
    return out


def call_tool(user, name, args):
    if name not in TOOLS or not RoleService().can(user, TOOLS[name][0]):
        return None
    try:
        result = getattr(Tools(user), name)(args or {})
        return {"content": [{"type": "text", "text": json.dumps(result, default=str)}],
                "structuredContent": result, "isError": False}
    except (ToolError, DomainError) as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}


def _error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def handle(user, msg):
    """One JSON-RPC message -> response dict, or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
    rid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:
        return None  # notification (e.g. notifications/initialized)
    if method == "initialize":
        asked = params.get("protocolVersion")
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": tool_list(user)}}
    if method == "tools/call":
        result = call_tool(user, params.get("name"), params.get("arguments"))
        if result is None:
            return _error(rid, -32602, f"Unknown tool: {params.get('name')}")
        return {"jsonrpc": "2.0", "id": rid, "result": result}
    return _error(rid, -32601, f"Method not found: {method}")


@csrf_exempt
def endpoint(request):
    if request.method != "POST":
        resp = HttpResponse(status=405)
        resp["Allow"] = "POST"
        return resp
    auth = request.headers.get("Authorization", "")
    user = authenticate_token(auth[7:].strip() if auth.lower().startswith("bearer ") else "")
    if user is None:
        resp = JsonResponse({"error": "Send a personal access token from Orion's Settings page as "
                                      "'Authorization: Bearer <token>'."}, status=401)
        resp["WWW-Authenticate"] = 'Bearer realm="orion"'
        return resp
    try:
        body = json.loads(request.body or b"null")
    except ValueError:
        return JsonResponse(_error(None, -32700, "Parse error"), status=400)
    if isinstance(body, list):
        out = [r for r in (handle(user, m) for m in body) if r is not None]
        return JsonResponse(out, safe=False) if out else HttpResponse(status=202)
    out = handle(user, body)
    return JsonResponse(out) if out is not None else HttpResponse(status=202)
