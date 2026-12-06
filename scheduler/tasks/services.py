"""Use cases for tasks: the two user stories in Sprint 1, plus the PM story.

    Story 1  add_task()       Given a team member is on the site,
                              when they add a new task (name, start and end date),
                              then it appears in the schedule as Not started
                              with its dependencies saved. Without a name or
                              dates: an error, and nothing is added.

    Story 2  update_status()  Given a user is viewing their schedule,
                              when they change a task's status,
                              then it is saved and shown immediately to
                              every relevant team member.

    PM story risk_report()    Given a schedule with tasks, the project manager
                              sees the task ordering and the critical path (the
                              tasks that delay the project if they slip).
             set_dependencies()
                              When a dependency would create a cycle, it is
                              flagged and rejected, so ordering and critical
                              path are never calculated on a looping schedule.

    Gantt story gantt_tasks() Given a team member is on the project, when they
                              open its Gantt chart, then they see one bar per
                              task, in dependency order, with its dates and
                              assignee. (Clients aren't members: they see their
                              project's chart, without assignees, through
                              clients.services.ClientDashboardService.)
             report_gantt_problem()
                              When the chart looks wrong, they report it to the
                              scrum master (the project's managers), who see the
                              open reports and resolve them.

    Standup story             Every change a standup reviews is written to the
                              activity log (TaskEvent) in the same transaction:
                              created, status changes, blocked / unblocked
                              (set_blocked, unblock), reassigned (reassign) and
                              due dates the engine moved. StandupService
                              (standup_service.py) reads that log.

TaskService depends on its collaborators through the constructor
(repository, scheduler, access, publisher, roles) rather than creating them itself.
That keeps coupling low: each one can be swapped, e.g. an in-memory
publisher in tests, without editing this file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from django.db import transaction
from django.utils import timezone

from accounts.services import RoleService
from common.errors import InvalidDependency, InvalidReport, InvalidTask, NotAllowed
from common.validation import check_name, check_text
from notifications.events import ProjectEvent
from notifications.publisher import EventPublisher
from projects.access import ProjectAccess
from scheduling import CycleError, Scheduler, TaskNode

from .models import GanttReport, Task, TaskEventKind, TaskKind, TaskStatus
from .repository import TaskRepository

REPORT_MAX_LENGTH = 1000
BLOCKED_REASON_MAX_LENGTH = 500

# Which activity-log entry a status change writes.
EVENT_FOR_STATUS = {
    TaskStatus.IN_PROGRESS: TaskEventKind.IN_PROGRESS,
    TaskStatus.COMPLETE: TaskEventKind.DONE,
    TaskStatus.TODO: TaskEventKind.REOPENED,
}


@dataclass(frozen=True)
class NewTask:
    """Input for story 1, already validated for shape by the API layer."""

    title: str
    start_date: date
    end_date: date
    description: str = ""
    assignee_id: int | None = None
    depends_on_ids: list[int] = field(default_factory=list)
    kind: str = TaskKind.TASK  # "task" or "bug"

    @property
    def duration_days(self) -> int:
        """The duration estimate. Both dates count, so Mon to Wed is 3 days."""
        return (self.end_date - self.start_date).days + 1


@dataclass(frozen=True)
class RiskReport:
    """What the PM sees for one project (PM story)."""

    order: list[Task]          # every task, in a valid dependency order
    critical_path: list[Task]  # the tasks that delay the project end if they slip
    project_end: date | None


class TaskService:
    def __init__(self, repository: TaskRepository, scheduler: Scheduler,
                 access: ProjectAccess, publisher: EventPublisher,
                 roles: RoleService | None = None):
        self._repo = repository
        self._scheduler = scheduler
        self._access = access
        self._publisher = publisher
        self._roles = roles or RoleService()

    # ---- Viewing the schedule (used by both stories) -------------------
    def get_project(self, user, project_id: int):
        self._access.require_member(user, project_id)
        return self._access.get_project(project_id)

    def list_schedule(self, user, project_id: int) -> list[Task]:
        self._access.require_member(user, project_id)
        return self._repo.list_for_project(project_id)

    def get_task(self, user, task_id: int) -> Task:
        """One task, for a member of its project (AI suggestions, MCP tools)."""
        task = self._repo.get(task_id)
        self._access.require_member(user, task.project_id)
        return task

    # ---- Story 1 -----------------------------------------------------
    def add_task(self, user, project_id: int, new: NewTask) -> Task:
        self._access.require_member(user, project_id)
        self._check_name_and_dates(project_id, new)
        if new.kind not in TaskKind.values:
            raise InvalidTask(f"Unknown task kind {new.kind!r}")
        self._check_assignee(project_id, new.assignee_id)
        self._check_dependencies_in_project(project_id, new.depends_on_ids)

        with transaction.atomic():
            task = self._repo.create(
                project_id=project_id, created_by=user, title=new.title,
                description=new.description, duration_days=new.duration_days,
                planned_start=new.start_date, assignee_id=new.assignee_id,
                depends_on_ids=new.depends_on_ids, kind=new.kind,
            )
            self._repo.log_event(task, TaskEventKind.CREATED, user, new_value=new.kind)
            self._reschedule(project_id, user)
            # Only tell other clients once the data is really saved.
            transaction.on_commit(lambda: self._publisher.publish(
                ProjectEvent.schedule_changed(project_id, reason="task_added", task_id=task.pk)
            ))

        task.refresh_from_db()
        return task

    # ---- Story 2 (+ User Story 2, Sprint 4) ----------------------------
    def can_change_status(self, user, task: Task) -> bool:
        """The task's assignee, or a project manager / admin (US2 S5, F5)."""
        if self._roles.can(user, "update_any_status"):
            return True
        return self._roles.can(user, "update_status") and task.assignee_id == user.pk

    def update_status(self, user, task_id: int, status: str) -> Task:
        """The only way a task's status changes, so every change is logged (US2 S2).
        An unknown status, or a user who may not change this task, changes and
        logs nothing (F3, F5); saving the same status logs nothing (F4)."""
        if status not in TaskStatus.values:
            raise InvalidTask(f"Unknown status {status!r}")
        task = self._repo.get(task_id)
        self._access.require_member(user, task.project_id)
        if not self.can_change_status(user, task):
            raise NotAllowed("Only the task's assignee, a project manager or an administrator "
                             "can change its status")

        with transaction.atomic():
            task = self._repo.get_for_update(task_id)  # read the real old value
            old = task.status
            if old == status:
                return task  # nothing changed: nothing to log or broadcast
            task = self._repo.save_status(task, status)
            self._repo.log_event(task, EVENT_FOR_STATUS[status], user, old, status)
            transaction.on_commit(lambda: self._publisher.publish(
                ProjectEvent.status_changed(task.project_id, task_id=task.pk,
                                            status=task.status, changed_by=user.pk)
            ))
        return task

    # ---- Standup story: blocked and reassigned ------------------------
    def set_blocked(self, user, task_id: int, reason: str) -> Task:
        """Mark a task blocked, saying why. Changing the reason of a task that's
        already blocked keeps the date it was first blocked."""
        reason = reason.strip()
        if not reason:
            raise InvalidTask("Say what the task is blocked on")
        if len(reason) > BLOCKED_REASON_MAX_LENGTH:
            raise InvalidTask(f"Keep the reason under {BLOCKED_REASON_MAX_LENGTH} characters")
        check_text(reason, InvalidTask, "Blocked reason")
        task = self._repo.get(task_id)
        self._access.require_member(user, task.project_id)
        self._require(user, "update_status", "Your role can't change tasks")
        if task.is_blocked and task.blocked_reason == reason:
            return task
        with transaction.atomic():
            old_reason = task.blocked_reason if task.is_blocked else ""
            task = self._repo.save_blocked(task, task.blocked_since or timezone.now(), reason)
            self._repo.log_event(task, TaskEventKind.BLOCKED, user, old_reason, reason)
            self._announce(task, "blocked", user)
        return task

    def unblock(self, user, task_id: int) -> Task:
        task = self._repo.get(task_id)
        self._access.require_member(user, task.project_id)
        self._require(user, "update_status", "Your role can't change tasks")
        if not task.is_blocked:
            return task
        with transaction.atomic():
            old_reason = task.blocked_reason
            task = self._repo.save_blocked(task, None, "")
            self._repo.log_event(task, TaskEventKind.UNBLOCKED, user, old_reason, "")
            self._announce(task, "unblocked", user)
        return task

    def reassign(self, user, task_id: int, assignee_id: int | None) -> Task:
        task = self._repo.get(task_id)
        self._access.require_member(user, task.project_id)
        self._require(user, "update_status", "Your role can't change tasks")
        if not self.can_change_status(user, task):
            # Otherwise anyone could take a task and then change its status (US2 F5).
            raise NotAllowed("Only the task's assignee, a project manager or an administrator "
                             "can reassign it")
        self._check_assignee(task.project_id, assignee_id)
        if task.assignee_id == assignee_id:
            return task
        with transaction.atomic():
            old = task.assignee_id
            task = self._repo.save_assignee(task, assignee_id)
            self._repo.log_event(task, TaskEventKind.REASSIGNED, user, old, assignee_id)
            self._announce(task, "reassigned", user)
        return task

    def _announce(self, task: Task, change: str, user) -> None:
        transaction.on_commit(lambda: self._publisher.publish(
            ProjectEvent.task_changed(task.project_id, task_id=task.pk, change=change,
                                      changed_by=user.pk)
        ))

    # ---- PM story ----------------------------------------------------
    def can_view_risk(self, user) -> bool:
        return self._roles.can(user, "view_risk")

    def risk_report(self, user, project_id: int) -> RiskReport:
        self._access.require_member(user, project_id)
        if not self.can_view_risk(user):
            raise NotAllowed("Only project managers and administrators can view schedule risk")

        project = self._access.get_project(project_id)
        tasks = self._repo.list_for_project(project_id)
        # Saved data never has a cycle (set_dependencies rejects those), so this can't raise.
        result = self._scheduler.compute(project.start_date, self._nodes(tasks))
        by_id = {t.pk: t for t in tasks}
        return RiskReport(
            order=[by_id[t] for t in result.order],
            critical_path=[by_id[t] for t in result.critical_path],
            project_end=result.project_end,
        )

    def set_dependencies(self, user, task_id: int, depends_on_ids: list[int]) -> Task:
        """Replace what a task depends on. A cycle is rejected and nothing changes."""
        task = self._repo.get(task_id)
        self._access.require_member(user, task.project_id)
        self._check_dependencies_in_project(task.project_id, depends_on_ids)

        with transaction.atomic():
            self._repo.set_dependencies(task, depends_on_ids)
            self._reschedule(task.project_id, user)  # raises InvalidDependency on a cycle -> rollback
            transaction.on_commit(lambda: self._publisher.publish(
                ProjectEvent.schedule_changed(task.project_id, reason="dependencies_changed",
                                              task_id=task.pk)
            ))

        task.refresh_from_db()
        return task

    # ---- Gantt story -------------------------------------------------
    def can_review_gantt_reports(self, user) -> bool:
        return self._roles.can(user, "review_gantt_reports")

    def assignable_members(self, project_id: int) -> list:
        """Project members who can work on tasks (never a client, even one who
        was added to the project before their role changed)."""
        members = self._access.get_project(project_id).members.order_by("username")
        return [u for u in members if self._roles.can(u, "update_status")]

    def gantt_tasks(self, user, project_id: int) -> list[Task]:
        """The team's Gantt chart: every task, in dependency order."""
        self._access.require_member(user, project_id)
        self._require(user, "view_gantt", "Your role can't view the Gantt chart")
        return self.tasks_in_dependency_order(project_id)

    def report_gantt_problem(self, user, project_id: int, message: str) -> GanttReport:
        """A team member reports that the chart looks wrong."""
        self._access.require_member(user, project_id)
        self._require(user, "report_gantt", "Your role can't report Gantt chart problems")
        return self.file_gantt_report(project_id, user, message)

    # The next two skip the access checks: the caller has already decided the
    # user may see this project (gantt_tasks / report_gantt_problem above for
    # members; ClientDashboardService for the client who owns it).
    def tasks_in_dependency_order(self, project_id: int) -> list[Task]:
        """Every task in a valid dependency order: a task always comes after
        the tasks it depends on. The dates are the saved schedule, the same
        ones the schedule table shows."""
        project = self._access.get_project(project_id)
        tasks = self._repo.list_for_project(project_id)
        # Saved data never has a cycle (set_dependencies rejects those), so this can't raise.
        order = self._scheduler.compute(project.start_date, self._nodes(tasks)).order
        by_id = {t.pk: t for t in tasks}
        return [by_id[t] for t in order]

    def file_gantt_report(self, project_id: int, reporter, message: str) -> GanttReport:
        message = message.strip()
        if not message:
            raise InvalidReport("Say what looks wrong on the chart")
        if len(message) > REPORT_MAX_LENGTH:
            raise InvalidReport(f"Keep the report under {REPORT_MAX_LENGTH} characters")
        check_text(message, InvalidReport, "Report")

        with transaction.atomic():
            report = self._repo.create_gantt_report(project_id=project_id, reporter=reporter,
                                                    message=message)
            transaction.on_commit(lambda: self._publisher.publish(
                ProjectEvent.gantt_reported(project_id, report_id=report.pk)
            ))
        return report

    def open_gantt_reports(self, user, project_id: int) -> list[GanttReport]:
        self._access.require_member(user, project_id)
        self._require(user, "review_gantt_reports",
                      "Only project managers and administrators can read Gantt chart reports")
        return self._repo.open_gantt_reports(project_id)

    def resolve_gantt_report(self, user, report_id: int) -> GanttReport:
        report = self._repo.get_gantt_report(report_id)
        self._access.require_member(user, report.project_id)
        self._require(user, "review_gantt_reports",
                      "Only project managers and administrators can resolve Gantt chart reports")
        if report.resolved_at is not None:
            return report
        with transaction.atomic():
            report = self._repo.resolve_gantt_report(report, user)
            transaction.on_commit(lambda: self._publisher.publish(
                ProjectEvent.gantt_reported(report.project_id, report_id=report.pk)
            ))
        return report

    # ---- helpers -----------------------------------------------------
    def _require(self, user, feature: str, message: str) -> None:
        if not self._roles.can(user, feature):
            raise NotAllowed(message)

    def _check_name_and_dates(self, project_id: int, new: NewTask) -> None:
        if not new.title.strip():
            raise InvalidTask("Give the task a name")
        check_name(new.title, InvalidTask)
        check_text(new.description or "", InvalidTask, "Description")
        if new.end_date < new.start_date:
            raise InvalidTask("The end date can't be before the start date")
        project_start = self._access.get_project(project_id).start_date
        if new.start_date < project_start:
            raise InvalidTask(f"The start date can't be before the project starts "
                              f"({project_start:%b %d, %Y})")

    def _check_assignee(self, project_id: int, assignee_id: int | None) -> None:
        if assignee_id is None:
            return
        if not self._access.is_member_id(assignee_id, project_id):
            raise InvalidTask("Assignee must be a member of the project")
        if assignee_id not in {u.pk for u in self.assignable_members(project_id)}:
            raise InvalidTask("Clients can't be assigned tasks")

    def _check_dependencies_in_project(self, project_id: int, dep_ids: list[int]) -> None:
        found = self._repo.ids_in_project(project_id, dep_ids)
        missing = set(dep_ids) - found
        if missing:
            raise InvalidDependency(f"Tasks {sorted(missing)} are not in this project")

    def _reschedule(self, project_id: int, user=None) -> None:
        """Rebuild the project's dependency graph and store the new dates.

        This is the single place a "task committed to the schedule" triggers
        the engine: cycle detection, ordering, dates, slack and critical path
        all come back in one ScheduleResult and are saved via the repository.
        Every due date that moves is logged, so the standup can show slips.
        """
        project = self._access.get_project(project_id)
        tasks = self._repo.list_for_project(project_id)
        try:
            result = self._scheduler.compute(project.start_date, self._nodes(tasks))
        except CycleError as exc:
            # Raising inside transaction.atomic() rolls the change back, so the
            # saved schedule (and its critical path) stays the last valid one.
            titles = {t.pk: t.title for t in tasks}
            loop = " → ".join(titles[n] for n in exc.nodes + exc.nodes[:1])
            raise InvalidDependency(
                f"Circular dependency: {loop}. Remove one of these dependencies "
                f"before the schedule can be ordered."
            ) from exc
        for task, old_end, new_end in self._repo.save_schedule(result):
            self._repo.log_event(task, TaskEventKind.RESCHEDULED, user,
                                 old_end.isoformat(), new_end.isoformat())

    @staticmethod
    def _nodes(tasks: list[Task]) -> list[TaskNode]:
        return schedule_nodes(tasks)


def schedule_nodes(tasks: list[Task]) -> list[TaskNode]:
    """What the engine needs from each task (also used by StandupService)."""
    return [
        TaskNode(id=t.pk, duration_days=t.duration_days,
                 depends_on=frozenset(d.pk for d in t.depends_on.all()),
                 earliest_start=t.planned_start)
        for t in tasks
    ]
