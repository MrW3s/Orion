"""Pages for the Orion 5.1 assistant features.

    GET  /projects/<id>/standup/summary/   a standup message to paste in Slack/Teams
                                           (?window= like the standup page, ?ai=0)
    GET  /projects/<id>/plan/              paste a brief
    POST /projects/<id>/plan/              action=draft: draft tasks to edit
                                           action=add:   add the ticked ones to the schedule
    GET  /projects/<id>/client-update/     a draft progress update for the client (?days=7)
    POST /projects/<id>/client-update/     post it to the client's dashboard
    POST /projects/<id>/describe-task/     fill the schedule page's Add task form from a sentence

Estimate accuracy and slip warnings are sections of the insights page (views.py);
Gantt report triage is part of the Gantt page (tasks/pages.py).
"""
import json
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from common.errors import DomainError, NotAllowed, NotAProjectMember
from projects.models import ClientUpdate

from .assistant import AssistantService
from .forms import BriefForm, ClientUpdateForm, DescribeTaskForm

PREFILL_KEY = "orion_task_prefill"


def _service_and_project(request, project_id, feature):
    service = AssistantService()
    try:
        project = service.project(request.user, project_id)
    except NotAProjectMember as exc:
        raise PermissionDenied(str(exc)) from exc
    if not service.can(request.user, feature):
        raise PermissionDenied("Your role doesn't include this")
    return service, project


# ---- standup summary ----------------------------------------------------------
@login_required
def standup_summary(request, project_id: int):
    service, project = _service_and_project(request, project_id, "connect_ai")
    window = request.GET.get("window", "since_last")
    start = end = None
    try:
        if window == "custom":
            start = date.fromisoformat(request.GET.get("from", ""))
            end = date.fromisoformat(request.GET.get("to", ""))
    except ValueError:
        window = "since_last"
    try:
        advice = service.standup_summary(request.user, project_id, window, start, end,
                                         use_ai=request.GET.get("ai") != "0")
    except DomainError as exc:  # e.g. a malformed custom window
        messages.error(request, str(exc))
        return redirect("project-standup", project_id=project_id)
    from tasks.container import standup_service
    return render(request, "ai/standup_summary.html", {
        "project": project, "advice": advice, "window": window,
        "windows": {k: v for k, v in standup_service().window_choices().items() if k != "custom"},
    })


# ---- plan from a brief ----------------------------------------------------------
@login_required
def plan(request, project_id: int):
    service, project = _service_and_project(request, project_id, "ai_planning")
    if request.method != "POST":
        return render(request, "ai/plan.html", {"project": project, "form": BriefForm()})

    if request.POST.get("action") == "add":
        return _add_plan(request, service, project)

    form = BriefForm(request.POST)
    if not form.is_valid():
        return render(request, "ai/plan.html", {"project": project, "form": form}, status=400)
    start = form.cleaned_data["start_date"]
    try:
        advice = service.plan_from_brief(request.user, project_id, form.cleaned_data["brief"], start,
                                         use_ai=request.POST.get("ai") != "0")
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        form.add_error(None, str(exc))
        return render(request, "ai/plan.html", {"project": project, "form": form}, status=400)
    rows = advice.data
    draft = [{k: r[k] for k in ("key", "title", "description", "duration_days", "depends_on_keys", "assignee")}
             for r in rows]
    titles = {r["key"]: r["title"] for r in rows}
    for r in rows:
        r["waits_for"] = [titles[d] for d in r["depends_on_keys"] if d in titles]
    plan_start = min(r["start_date"] for r in rows)
    return render(request, "ai/plan.html", {
        "project": project, "form": form, "advice": advice, "rows": rows,
        "draft_json": json.dumps(draft), "plan_start": plan_start.isoformat(), "plan_start_date": plan_start,
        "plan_end": max(r["end_date"] for r in rows),
        "total_days": sum(r["duration_days"] for r in rows),
    })


def _add_plan(request, service, project):
    try:
        draft = json.loads(request.POST.get("draft") or "[]")
        start = date.fromisoformat(request.POST.get("start") or "")
        if not isinstance(draft, list):
            raise ValueError
    except ValueError:
        messages.error(request, "That draft couldn't be read. Make it again.")
        return redirect("plan-from-brief", project_id=project.pk)
    picked = []
    for item in draft:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if f"pick-{key}" not in request.POST:
            continue
        item = dict(item)
        item["title"] = request.POST.get(f"title-{key}", item.get("title", ""))
        try:
            item["duration_days"] = int(request.POST.get(f"days-{key}", item.get("duration_days", 1)))
        except ValueError:
            item["duration_days"] = 1
        picked.append(item)
    # Re-check everything that came back from the browser, like a fresh model answer.
    rows = service.clean_plan(picked, service.members_of(project.pk))
    if len(rows) != len(picked):
        messages.error(request, "Some task names were empty or had characters Orion doesn't allow. "
                                "Nothing was added.")
        return redirect("plan-from-brief", project_id=project.pk)
    try:
        created = service.add_plan(request.user, project.pk, rows, start)
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        messages.error(request, f"Nothing was added: {exc}.")
        return redirect("plan-from-brief", project_id=project.pk)
    messages.success(request, f"Added {len(created)} task{'s' if len(created) != 1 else ''} to the schedule.")
    return redirect("project-schedule", project_id=project.pk)


# ---- client update ----------------------------------------------------------
@login_required
def client_update(request, project_id: int):
    service, project = _service_and_project(request, project_id, "ai_planning")
    advice = None
    if request.method == "POST":
        form = ClientUpdateForm(request.POST)
        if form.is_valid():
            try:
                service.post_client_update(request.user, project_id, form.cleaned_data["text"])
            except NotAllowed as exc:
                raise PermissionDenied(str(exc)) from exc
            except DomainError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f"Posted. {project.owner.username if project.owner else 'The client'} "
                                          "sees it on their dashboard.")
                return redirect("client-update", project_id=project_id)
    else:
        try:
            days = int(request.GET.get("days", 7))
        except ValueError:
            days = 7
        advice = service.client_update_draft(request.user, project_id, days,
                                             use_ai=request.GET.get("ai") != "0")
        form = ClientUpdateForm(initial={"text": advice.data["text"]})
    return render(request, "ai/client_update.html", {
        "project": project, "form": form, "advice": advice,
        "days": request.GET.get("days", "7"),
        "updates": ClientUpdate.objects.filter(project=project).select_related("author")[:10],
    }, status=400 if request.method == "POST" else 200)


# ---- describe a task ----------------------------------------------------------
@login_required
@require_POST
def describe_task(request, project_id: int):
    service, _ = _service_and_project(request, project_id, "connect_ai")
    form = DescribeTaskForm(request.POST)
    back = reverse("project-schedule", args=[project_id]) + "#add-task"
    if not form.is_valid():
        messages.error(request, "Describe the task first.")
        return redirect(back)
    try:
        advice = service.describe_task(request.user, project_id, form.cleaned_data["text"])
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        messages.error(request, str(exc))
        return redirect(back)
    fields = dict(advice.data)
    fields["start_date"], fields["end_date"] = fields["start_date"].isoformat(), fields["end_date"].isoformat()
    request.session[PREFILL_KEY] = {"project_id": project_id, "fields": fields}
    if advice.ai_used:
        text = "Your AI model filled in the Add task form below. Check it, then press Add task."
    else:
        text = ("Orion filled in the Add task form below from your description. Check each field, "
                "then press Add task.")
        if service.can(request.user, "connect_ai") and "Settings" in advice.ai_note:
            text += " An AI model (Settings) reads descriptions better."
    messages.success(request, text)
    return redirect(back)


def pop_prefill(request, project_id: int):
    """The schedule page's Add task initial values, if describe_task just made some."""
    data = request.session.get(PREFILL_KEY)
    if not data or data.get("project_id") != project_id:
        return None
    del request.session[PREFILL_KEY]
    return data["fields"]
