"""Server-rendered project pages: a simple stand-in until the React UI exists.

    GET  /projects/<id>/        the project's schedule + an "Add a task" form
    POST /projects/<id>/        story 1: add a task from the form
                                PM story: change what a task depends on (cycles are rejected)
                                standup story: change a task's status, assignee or blocked state
    GET  /projects/<id>/gantt/  Gantt story: one bar per task, in dependency order
    POST /projects/<id>/gantt/  Gantt story: report that the chart looks wrong
    POST /projects/<id>/gantt/reports/<report_id>/resolve/
                                Gantt story: a project manager marks a report resolved
    GET  /projects/<id>/dashboard/
                                User Story 2: status tiles, the 10 newest status changes and a
                                card per assignee (project managers and admins on the project)
    POST /tasks/<task_id>/status/
                                User Story 2: change a task's status (its assignee, a project
                                manager or an admin); logged like every status change
    GET  /projects/<id>/standup/
                                standup story: the page shell; standup.js fills it from
                                GET /api/projects/<id>/standup/

The schedule page also lists the notes the project's client has left (client
dashboard story). A client who opens either page is sent to their own
view-only dashboard instead, which has its own Gantt chart without assignees.

Like views.py, every request goes through task_service(); the rules live in services.py.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.services import RoleService
from common.errors import (DomainError, InvalidTask, NotAllowed, NotAProjectMember, ProjectNotFound,
                           TaskNotFound)
from projects.access import ProjectAccess

from .container import standup_service, status_dashboard_service, task_service
from .forms import AddTaskForm, EditDependenciesForm, GanttReportForm, UpdateTaskForm
from .gantt import build_chart
from .models import TaskStatus
from .services import NewTask


def _turn_away(request, project_id: int, exc: Exception):
    if RoleService().can(request.user, "client_dashboard"):
        # Clients get the view-only version, which also turns away projects they don't own.
        return redirect("client-project", project_id=project_id)
    raise PermissionDenied(str(exc)) from exc


@login_required
def schedule(request, project_id: int):
    service = task_service()
    try:
        project = service.get_project(request.user, project_id)
    except NotAProjectMember as exc:
        return _turn_away(request, project_id, exc)
    tasks = service.list_schedule(request.user, project_id)

    # Three forms post to this page; the other two forms' fields carry a "deps-" / "upd-" prefix.
    posted = request.POST if request.method == "POST" else {}
    editing_deps, updating = "deps-task_id" in posted, "upd-task_id" in posted
    members = service.assignable_members(project_id)
    deps_form = EditDependenciesForm(posted if editing_deps else None, tasks=tasks, prefix="deps")
    update_form = UpdateTaskForm(posted if updating else None, members=members, tasks=tasks,
                                 prefix="upd")
    prefill = None
    if not posted:
        from ai.views_assist import pop_prefill  # v5.1: "Describe a task" fills this form in
        prefill = pop_prefill(request, project_id)
    form = AddTaskForm(posted if posted and not (editing_deps or updating) else None,
                       members=members, tasks=tasks, initial=prefill)

    if update_form.is_valid():
        try:
            task = _apply_update(service, request.user, update_form.cleaned_data)
        except DomainError as exc:
            update_form.add_error(None, str(exc))
        else:
            messages.success(request, f"Updated “{task.title}”.")
            return redirect("project-schedule", project_id=project_id)

    if deps_form.is_valid():
        try:
            task = service.set_dependencies(request.user, deps_form.cleaned_data["task_id"],
                                            deps_form.cleaned_data["depends_on_ids"])
        except DomainError as exc:  # e.g. a circular dependency
            deps_form.add_error(None, str(exc))
        else:
            messages.success(request, f"Updated what “{task.title}” depends on.")
            return redirect("project-schedule", project_id=project_id)

    if form.is_valid():
        try:
            task = service.add_task(request.user, project_id, NewTask(**form.cleaned_data))
        except DomainError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"Added “{task.title}” to the schedule.")
            return redirect("project-schedule", project_id=project_id)

    can_review = service.can_review_gantt_reports(request.user)
    return render(request, "tasks/schedule.html", {
        "project": project, "tasks": tasks, "form": form, "deps_form": deps_form,
        "update_form": update_form,
        # So the page can tick a task's current dependencies when it's picked
        "current_deps": {t.pk: [d.pk for d in t.depends_on.all()] for t in tasks},
        # ...and fill in the update form with a task's current state
        "current_state": {t.pk: {"status": t.status, "assignee_id": t.assignee_id,
                                 "blocked": t.is_blocked, "blocked_reason": t.blocked_reason}
                          for t in tasks},
        "show_risk": service.can_view_risk(request.user),  # PM story: slack + critical path
        "show_dashboard": status_dashboard_service().can_view(request.user),  # User Story 2
        "show_ai": RoleService().can(request.user, "ai_dependencies")
                   or RoleService().can(request.user, "ai_planning"),
        "can_describe": RoleService().can(request.user, "connect_ai"),
        "prefilled": bool(prefill),
        "slipping": _slipping(request.user, tasks),
        "open_reports": len(service.open_gantt_reports(request.user, project_id)) if can_review else 0,
    })


def _slipping(user, tasks) -> int:
    """v5.1: how many tasks will push the project end back (PMs and admins see a banner)."""
    if not RoleService().can(user, "ai_planning"):
        return 0
    from ai.signals import slip_warnings
    start = tasks[0].project.start_date if tasks else None
    return sum(1 for w in slip_warnings(tasks, project_start=start) if w.project_delay_days > 0)


def _apply_update(service, user, data):
    """Save only what changed; each service call is a no-op when nothing did."""
    task_id = data["task_id"]
    service.update_status(user, task_id, data["status"])
    service.reassign(user, task_id, data["assignee_id"])
    if data["blocked"]:
        return service.set_blocked(user, task_id, data["blocked_reason"])
    return service.unblock(user, task_id)


@login_required
def gantt(request, project_id: int):
    service = task_service()
    try:
        project = service.get_project(request.user, project_id)
        tasks = service.gantt_tasks(request.user, project_id)
    except NotAProjectMember as exc:
        return _turn_away(request, project_id, exc)
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc

    form = GanttReportForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            service.report_gantt_problem(request.user, project_id, form.cleaned_data["message"])
        except NotAllowed as exc:
            raise PermissionDenied(str(exc)) from exc
        except DomainError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Thanks. Your report was sent to the project's scrum master.")
            return redirect("project-gantt", project_id=project_id)

    can_review = service.can_review_gantt_reports(request.user)
    triage = None
    if can_review and request.GET.get("triage") == "1":  # v5.1: likely causes behind each report
        from ai.assistant import AssistantService
        triage = AssistantService(task_service=service).triage_reports(
            request.user, project_id, use_ai=request.GET.get("ai") != "0")
    return render(request, "tasks/gantt.html", {
        "triage": triage,
        "project": project,
        "chart": build_chart(tasks, timezone.localdate()),
        "form": form,
        "show_assignees": True,
        "show_risk": service.can_view_risk(request.user),
        "can_review": can_review,
        "reports": service.open_gantt_reports(request.user, project_id) if can_review else [],
    })


@login_required
def standup(request, project_id: int):
    service = task_service()
    try:
        project = service.get_project(request.user, project_id)
    except NotAProjectMember as exc:
        return _turn_away(request, project_id, exc)
    return render(request, "tasks/standup.html", {
        "project": project,
        "projects": ProjectAccess().member_projects(request.user),
        "windows": standup_service().window_choices(),
        "window": request.GET.get("window", "since_last"),
        "date_from": request.GET.get("from", ""),
        "date_to": request.GET.get("to", ""),
        "can_summarize": RoleService().can(request.user, "connect_ai"),  # v5.1
    })


@login_required
@require_POST
def resolve_gantt_report(request, project_id: int, report_id: int):
    try:
        service = task_service()
        report = service.resolve_gantt_report(request.user, report_id)
    except (NotAProjectMember, NotAllowed) as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        messages.error(request, str(exc))
    else:
        reporter = report.reporter.username if report.reporter else "a former user"
        messages.success(request, f"Marked {reporter}’s report as resolved.")
    return redirect("project-gantt", project_id=project_id)


# ---- User Story 2: project status dashboard ------------------------------
@login_required
def project_dashboard(request, project_id: int):
    """Anonymous: login page. Client: their own dashboard. Team member: 403.
    Unknown project: 404. Not on the project: 403, like every team page."""
    if RoleService().can(request.user, "client_dashboard"):
        return redirect("client-dashboard")
    service = status_dashboard_service()
    try:
        board = service.dashboard(request.user, project_id)
    except ProjectNotFound:
        raise Http404("No such project") from None
    except (NotAllowed, NotAProjectMember) as exc:
        raise PermissionDenied(str(exc)) from exc
    return render(request, "tasks/project_dashboard.html", {
        "project": board.project, "tiles": board.tiles, "timeline": board.timeline,
        "members": board.members, "tasks": board.tasks, "statuses": TaskStatus.choices,
    })


@login_required
@require_POST
def update_task_status(request, task_id: int):
    """Change one task's status from a form. Bad status: 400, nothing changes."""
    service = task_service()
    try:
        task = service.update_status(request.user, task_id, request.POST.get("status", ""))
    except TaskNotFound:
        raise Http404("No such task") from None
    except (NotAllowed, NotAProjectMember) as exc:
        raise PermissionDenied(str(exc)) from exc
    except InvalidTask as exc:
        return HttpResponseBadRequest(str(exc))
    messages.success(request, f"“{task.title}” is now {task.get_status_display()}.")
    # Back to the dashboard for managers; the schedule for an assignee (no dashboard).
    if status_dashboard_service().can_view(request.user):
        return redirect("project-dashboard", project_id=task.project_id)
    return redirect("project-schedule", project_id=task.project_id)
