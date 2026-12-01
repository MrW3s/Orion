"""Use case for User Story 2 (Sprint 4): the project status dashboard.

    US2 dashboard()   Given a project manager or administrator on the project,
                      when they open its status dashboard,
                      then they see tiles for Not started, In progress, Complete,
                      Overdue (end date before today and not Complete) and percent
                      complete (Complete / total x 100, rounded); the 10 newest
                      status changes, newest first; and one card per assignee with
                      counts by status, plus an Unassigned card.

The status changes come from the activity log the standup story added
(TaskEvent): TaskService.update_status() writes one in the same transaction
as every status change, so there's no separate status-history table.

Who may open it: project managers and admins (feature "view_status_dashboard")
who are members of the project, like every other team page. Changing a status
goes through TaskService.update_status(), which allows the task's assignee, a
project manager or an admin.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from django.utils import timezone

from accounts.services import RoleService
from common.errors import NotAllowed, ProjectNotFound
from projects.access import ProjectAccess
from projects.models import Project

from .models import Task, TaskStatus
from .repository import TaskRepository

TIMELINE_LENGTH = 10
UNASSIGNED = "Unassigned"


@dataclass(frozen=True)
class StatusTiles:
    not_started: int
    in_progress: int
    complete: int
    overdue: int
    percent_complete: int


@dataclass(frozen=True)
class MemberCard:
    name: str
    not_started: int
    in_progress: int
    complete: int


@dataclass(frozen=True)
class StatusChange:
    """One timeline row: who moved which task from what to what, and when."""

    id: int
    task: str
    changed_by: str | None
    old_status: str   # "Not Started" / "In Progress" / "Complete", as on the tiles
    new_status: str
    changed_at: datetime


@dataclass(frozen=True)
class StatusDashboard:
    project: object
    tiles: StatusTiles
    timeline: list[StatusChange]
    members: list[MemberCard]
    tasks: list[Task]


def _label(value: str) -> str:
    """"in_progress" -> "In Progress", the wording the tiles use."""
    return TaskStatus(value).label.title() if value in TaskStatus.values else value


class StatusDashboardService:
    def __init__(self, repository: TaskRepository, access: ProjectAccess,
                 roles: RoleService | None = None):
        self._repo = repository
        self._access = access
        self._roles = roles or RoleService()

    def can_view(self, user) -> bool:
        return self._roles.can(user, "view_status_dashboard")

    def dashboard(self, user, project_id: int, today: date | None = None) -> StatusDashboard:
        if not self.can_view(user):
            raise NotAllowed("Only project managers and administrators can open the status dashboard")
        try:
            project = self._access.get_project(project_id)
        except Project.DoesNotExist:
            raise ProjectNotFound(f"Project {project_id} does not exist") from None
        self._access.require_member(user, project_id)
        today = today or timezone.localdate()
        tasks = self._repo.list_for_project(project_id)
        return StatusDashboard(
            project=project,
            tiles=self._tiles(tasks, today),
            timeline=[
                StatusChange(id=e.pk, task=e.task.title,
                             changed_by=e.actor.get_username() if e.actor else None,
                             old_status=_label(e.old_value), new_status=_label(e.new_value),
                             changed_at=e.created_at)
                for e in self._repo.latest_status_changes(project_id, TIMELINE_LENGTH)
            ],
            members=self._members(tasks),
            tasks=sorted(tasks, key=lambda t: (t.scheduled_end or date.max, t.pk)),
        )

    @staticmethod
    def _tiles(tasks: list[Task], today: date) -> StatusTiles:
        count = lambda status: sum(t.status == status for t in tasks)  # noqa: E731
        complete = count(TaskStatus.COMPLETE)
        return StatusTiles(
            not_started=count(TaskStatus.TODO),
            in_progress=count(TaskStatus.IN_PROGRESS),
            complete=complete,
            overdue=sum(t.status != TaskStatus.COMPLETE and t.scheduled_end is not None
                        and t.scheduled_end < today for t in tasks),
            percent_complete=round(complete * 100 / len(tasks)) if tasks else 0,
        )

    @staticmethod
    def _members(tasks: list[Task]) -> list[MemberCard]:
        """One card per assignee, by name, then Unassigned if any task has no one."""
        groups: dict[str | None, list[Task]] = {}
        for t in tasks:
            groups.setdefault(t.assignee.get_username() if t.assignee else None, []).append(t)
        names = sorted(n for n in groups if n is not None) + ([None] if None in groups else [])
        return [MemberCard(
            name=name or UNASSIGNED,
            not_started=sum(t.status == TaskStatus.TODO for t in groups[name]),
            in_progress=sum(t.status == TaskStatus.IN_PROGRESS for t in groups[name]),
            complete=sum(t.status == TaskStatus.COMPLETE for t in groups[name]),
        ) for name in names]
