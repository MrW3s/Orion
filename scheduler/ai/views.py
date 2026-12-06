"""Pages for AI assistance.

Settings (sections of /settings/, rendered by accounts.views.render_settings):
    POST /settings/ai/                 save your AI model (provider, model, base URL, key)
    POST /settings/ai/test/            test the saved model
    POST /settings/ai/disconnect/      forget your model and key
    POST /settings/tokens/             new MCP access token (shown once)
    POST /settings/tokens/<id>/revoke/ revoke one

Insights:
    GET  /projects/<id>/insights/      scope check, staffing (?task=<id>), dependencies (?deps=1)
                                       ?explain=1 asks the AI model to explain the scope check
                                       ?ai=0 skips the AI model and shows Orion's own ranking
    POST /projects/<id>/insights/assign/      assign from a staffing suggestion
    POST /projects/<id>/insights/dependency/  add a suggested dependency
    POST /projects/<id>/insights/deadline/    set or clear the project's deadline
    GET  /insights/capacity/           can the team take on a new project?

Every request goes through AdvisorService / AISettingsService; the rules live there.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.views import render_settings
from common.errors import DomainError, NotAllowed, NotAProjectMember
from tasks.models import TaskStatus

from . import insights
from .advisor import AdvisorService, model_for
from .forms import AIModelForm, CapacityForm, DeadlineForm, TokenForm
from .services import AISettingsService


def _settings_url(section):
    return reverse("settings") + f"#{section}"


# ---- Settings > AI model ---------------------------------------------------
@login_required
@require_POST
def save_model(request):
    service = AISettingsService()
    form = AIModelForm(request.POST)
    if form.is_valid():
        try:
            service.save_model(request.user, **form.cleaned_data)
        except NotAllowed as exc:
            raise PermissionDenied(str(exc)) from exc
        except DomainError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Your AI model was saved. Use Test connection to check it.")
            return redirect(_settings_url("ai"))
    return render_settings(request, status=400, ai_form=form, section="ai")


@login_required
@require_POST
def test_model(request):
    try:
        ok, text = AISettingsService().test(request.user)
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    (messages.success if ok else messages.error)(request, text)
    return redirect(_settings_url("ai"))


@login_required
@require_POST
def disconnect_model(request):
    try:
        AISettingsService().disconnect(request.user)
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    messages.success(request, "Your AI model and its key were removed.")
    return redirect(_settings_url("ai"))


# ---- Settings > MCP access --------------------------------------------------
@login_required
@require_POST
def create_token(request):
    form = TokenForm(request.POST)
    if form.is_valid():
        try:
            row, raw = AISettingsService().create_token(request.user, form.cleaned_data["name"])
        except NotAllowed as exc:
            raise PermissionDenied(str(exc)) from exc
        except DomainError as exc:
            form.add_error(None, str(exc))
        else:
            # Shown on this response only; it's never stored, so a reload hides it.
            return render_settings(request, new_token=raw, new_token_name=row.name, section="mcp")
    return render_settings(request, status=400, token_form=form, section="mcp")


@login_required
@require_POST
def revoke_token(request, token_id: int):
    try:
        AISettingsService().revoke_token(request.user, token_id)
    except DomainError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "The token was revoked. Anything using it is disconnected.")
    return redirect(_settings_url("mcp"))


# ---- Insights ---------------------------------------------------------------
def _advisor_or_403(request, project_id):
    from .assistant import AssistantService
    advisor = AssistantService()
    try:
        project = advisor.project(request.user, project_id)
    except NotAProjectMember as exc:
        raise PermissionDenied(str(exc)) from exc
    if not (advisor.can_plan(request.user) or advisor.can_suggest_dependencies(request.user)):
        raise PermissionDenied("Your role doesn't include AI suggestions")
    return advisor, project


@login_required
def project_insights(request, project_id: int):
    advisor, project = _advisor_or_403(request, project_id)
    user = request.user
    use_ai = request.GET.get("ai") != "0"
    ctx = {"project": project, "can_plan": advisor.can_plan(user),
           "can_deps": advisor.can_suggest_dependencies(user),
           "model": model_for(user), "use_ai": use_ai}

    if ctx["can_plan"]:
        explain = request.GET.get("explain") == "1"
        ctx["scope"] = advisor.check_scope(user, project_id, use_ai=explain and use_ai)
        ctx["explained"] = explain
        ctx["deadline_form"] = DeadlineForm(initial={"deadline": project.deadline})
        tasks = advisor.schedule(user, project_id)
        ctx["open_tasks"] = [t for t in tasks if t.status != TaskStatus.COMPLETE]
        task_id = request.GET.get("task", "")
        if task_id.isdigit():
            try:
                ctx["staffing"] = advisor.suggest_assignees(user, int(task_id), use_ai=use_ai)
            except DomainError as exc:
                messages.error(request, str(exc))
        ctx["picked_task"] = int(task_id) if task_id.isdigit() else None
        # v5.1: early warnings and estimate accuracy
        ctx["warnings"] = advisor.slip_warnings(user, project_id,
                                                  use_ai=use_ai and request.GET.get("explain_slips") == "1")
        ctx["explained_slips"] = request.GET.get("explain_slips") == "1"
        ctx["accuracy"] = advisor.estimate_accuracy(user, project_id)

    if ctx["can_deps"] and request.GET.get("deps") == "1":
        ctx["deps"] = advisor.suggest_dependencies(user, project_id, use_ai=use_ai)
    return render(request, "ai/insights.html", ctx)


def _back(project_id, **params):
    url = reverse("project-insights", args=[project_id])
    query = "&".join(f"{k}={v}" for k, v in params.items() if v not in (None, ""))
    return redirect(url + ("?" + query if query else ""))


@login_required
@require_POST
def assign_from_suggestion(request, project_id: int):
    advisor, _ = _advisor_or_403(request, project_id)
    try:
        task_id, user_id = int(request.POST["task_id"]), int(request.POST["user_id"])
        task = advisor.get_task_in(request.user, project_id, task_id)
        task = advisor.assign(request.user, task.pk, user_id)
    except (KeyError, ValueError):
        messages.error(request, "Pick a task and a person.")
        return _back(project_id)
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        messages.error(request, str(exc))
        return _back(project_id, task=request.POST.get("task_id"))
    messages.success(request, f"Assigned “{task.title}” to {task.assignee.username}.")
    return _back(project_id, task=task.pk)


@login_required
@require_POST
def add_suggested_dependency(request, project_id: int):
    advisor, _ = _advisor_or_403(request, project_id)
    try:
        task_id, dep_id = int(request.POST["task_id"]), int(request.POST["depends_on_id"])
        advisor.get_task_in(request.user, project_id, task_id)
        task = advisor.add_dependency(request.user, task_id, dep_id)
    except (KeyError, ValueError):
        messages.error(request, "Pick the two tasks.")
        return _back(project_id)
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        messages.error(request, str(exc))
        return _back(project_id, deps=1, ai=request.POST.get("ai"))
    messages.success(request, f"“{task.title}” now waits for the task you picked. The schedule was updated.")
    return _back(project_id, deps=1, ai=request.POST.get("ai"))


@login_required
@require_POST
def set_deadline(request, project_id: int):
    advisor, _ = _advisor_or_403(request, project_id)
    form = DeadlineForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a valid date.")
        return _back(project_id)
    try:
        project = advisor.set_deadline(request.user, project_id, form.cleaned_data["deadline"])
    except NotAllowed as exc:
        raise PermissionDenied(str(exc)) from exc
    except DomainError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Deadline set to {project.deadline:%b %d, %Y}." if project.deadline
                         else "Deadline cleared. The scope check now uses the planned end.")
    return _back(project_id)


@login_required
def capacity(request):
    advisor = AdvisorService()
    if not advisor.can_plan(request.user):
        raise PermissionDenied("Only project managers and admins can check capacity")
    staff = insights.all_staff()
    form = CapacityForm(request.GET or None, staff=staff)
    result = None
    if form.is_valid():
        d = form.cleaned_data
        try:
            result = advisor.check_new_project(request.user, d["work_days"], d["start_date"],
                                               d["deadline"], d["member_ids"]).data
        except DomainError as exc:
            form.add_error(None, str(exc))
    return render(request, "ai/capacity.html", {"form": form, "result": result})
