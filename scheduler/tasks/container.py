"""Composition root: the ONE place that decides which concrete classes
TaskService gets. Views call task_service(); tests build TaskService
themselves with fakes (e.g. InMemoryPublisher)."""
from accounts.services import RoleService
from notifications.publisher import ChannelsPublisher
from projects.access import ProjectAccess
from scheduling import Scheduler

from .repository import TaskRepository
from .dashboard_service import StatusDashboardService
from .services import TaskService
from .standup_service import StandupService


def task_service() -> TaskService:
    return TaskService(
        repository=TaskRepository(),
        scheduler=Scheduler(),
        access=ProjectAccess(),
        publisher=ChannelsPublisher(),
        roles=RoleService(),
    )


def standup_service() -> StandupService:
    return StandupService(
        repository=TaskRepository(),
        scheduler=Scheduler(),
        access=ProjectAccess(),
        roles=RoleService(),
    )


def status_dashboard_service() -> StatusDashboardService:
    return StatusDashboardService(
        repository=TaskRepository(),
        access=ProjectAccess(),
        roles=RoleService(),
    )
