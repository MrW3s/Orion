"""User Story 2 - Project Status Dashboard. Test IDs match the Sprint 4 report (TC2-xx).

Adapted from the US2 handoff to Orion's names: roles live on Profile, statuses are
todo / in_progress / complete, a task's name is `title` and its end date is
`scheduled_end`, and status changes are logged as TaskEvent rows (the activity
log the standup story added). As on every team page, the PM and admin are
members of the project.

Run just these:  python manage.py test tasks.test_status_dashboard
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile, Role
from projects.models import Project

from .models import Task, TaskEvent, TaskStatus

User = get_user_model()
TODAY = timezone.localdate()
S = TaskStatus


def make_user(username, role):
    user = User.objects.create_user(username, password="Orion!2026")
    Profile.objects.create(user=user, role=role)
    return user


class DashboardTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pm = make_user("pm_dana", Role.PROJECT_MANAGER)
        cls.admin = make_user("admin_lee", Role.ADMIN)
        cls.alice = make_user("alice", Role.TEAM_MEMBER)
        cls.bob = make_user("bob", Role.TEAM_MEMBER)
        cls.client_user = make_user("client_acme", Role.CLIENT)
        cls.project = Project.objects.create(name="Website Redesign", start_date=TODAY - timedelta(days=14),
                                             owner=cls.client_user)
        cls.project.members.add(cls.pm, cls.admin, cls.alice, cls.bob)

        def mk(title, days_from_today, status, assignee=None):
            return Task.objects.create(project=cls.project, title=title, status=status, assignee=assignee,
                                       planned_start=TODAY - timedelta(days=14),
                                       scheduled_start=TODAY - timedelta(days=14),
                                       scheduled_end=TODAY + timedelta(days=days_from_today))
        cls.wireframes = mk("Wireframes", -5, S.COMPLETE, cls.alice)
        cls.homepage = mk("Build homepage", -1, S.IN_PROGRESS, cls.alice)
        cls.copy = mk("Write copy", 0, S.IN_PROGRESS, cls.bob)
        cls.qa = mk("QA pass", 7, S.TODO)
        cls.url = reverse("project-dashboard", args=[cls.project.id])

    def status_url(self, task):
        return reverse("update-task-status", args=[task.id])

    def status_log(self, task=None):
        changes = TaskEvent.objects.filter(kind__in=["in_progress", "done", "reopened"])
        return changes.filter(task=task) if task else changes


class SuccessScenarios(DashboardTestBase):
    def test_TC2_01_tiles_show_counts_overdue_and_percent(self):
        self.client.force_login(self.pm)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        t = r.context["tiles"]
        self.assertEqual((t.not_started, t.in_progress, t.complete), (1, 2, 1))
        self.assertEqual(t.overdue, 1)          # only "Build homepage" (due yesterday)
        self.assertEqual(t.percent_complete, 25)
        self.assertContains(r, "25% complete")

    def test_TC2_02_status_change_is_logged_and_shown(self):
        self.client.force_login(self.pm)
        r = self.client.post(self.status_url(self.qa), {"status": "in_progress"})
        self.assertEqual(r.status_code, 302)
        log = self.status_log(self.qa).get()
        self.assertEqual((log.old_value, log.new_value, log.actor), ("todo", "in_progress", self.pm))
        r = self.client.get(self.url)
        self.assertContains(r, 'pm_dana moved "QA pass" from Not Started to In Progress')

    def test_TC2_03_timeline_newest_first_max_10(self):
        self.client.force_login(self.pm)
        for i in range(12):  # 12 changes, alternating
            self.client.post(self.status_url(self.qa), {"status": "in_progress" if i % 2 == 0 else "todo"})
        self.assertEqual(self.status_log(self.qa).count(), 12)
        timeline = list(self.client.get(self.url).context["timeline"])
        self.assertEqual(len(timeline), 10)
        ids = [e.id for e in timeline]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_TC2_04_member_cards_include_unassigned(self):
        self.client.force_login(self.pm)
        cards = {m.name: m for m in self.client.get(self.url).context["members"]}
        self.assertEqual(set(cards), {"alice", "bob", "Unassigned"})
        self.assertEqual((cards["alice"].in_progress, cards["alice"].complete), (1, 1))
        self.assertEqual(cards["bob"].in_progress, 1)
        self.assertEqual(cards["Unassigned"].not_started, 1)

    def test_TC2_05_empty_project_shows_zeros(self):
        empty = Project.objects.create(name="Empty Project", start_date=TODAY)
        empty.members.add(self.pm)
        self.client.force_login(self.pm)
        r = self.client.get(reverse("project-dashboard", args=[empty.id]))
        self.assertEqual(r.status_code, 200)
        t = r.context["tiles"]
        self.assertEqual((t.not_started, t.in_progress, t.complete, t.overdue, t.percent_complete),
                         (0, 0, 0, 0, 0))
        self.assertContains(r, "No activity yet")

    def test_TC2_06_admin_can_view(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_TC2_07_assignee_can_update_own_task(self):
        self.client.force_login(self.bob)
        r = self.client.post(self.status_url(self.copy), {"status": "complete"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.status_log(self.copy).get().actor, self.bob)


class FailureScenarios(DashboardTestBase):
    def test_TC2_08_client_redirected_to_client_dashboard(self):
        self.client.force_login(self.client_user)
        r = self.client.get(self.url)
        self.assertRedirects(r, reverse("client-dashboard"), fetch_redirect_response=False)

    def test_TC2_09_team_member_forbidden(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_TC2_10_anonymous_sent_to_login(self):
        r = self.client.get(self.url)
        self.assertRedirects(r, f"/login/?next={self.url}", fetch_redirect_response=False)

    def test_TC2_11_unknown_project_404(self):
        self.client.force_login(self.pm)
        self.assertEqual(self.client.get(reverse("project-dashboard", args=[9999])).status_code, 404)

    def test_TC2_12_invalid_status_rejected_no_log(self):
        self.client.force_login(self.pm)
        r = self.client.post(self.status_url(self.qa), {"status": "Done"})
        self.assertEqual(r.status_code, 400)
        self.qa.refresh_from_db()
        self.assertEqual(self.qa.status, S.TODO)
        self.assertFalse(TaskEvent.objects.exists())

    def test_TC2_13_same_status_not_logged(self):
        self.client.force_login(self.pm)
        self.client.post(self.status_url(self.qa), {"status": "todo"})
        self.assertFalse(TaskEvent.objects.exists())

    def test_TC2_14_non_assignee_cannot_change_status(self):
        self.client.force_login(self.bob)
        r = self.client.post(self.status_url(self.homepage), {"status": "complete"})  # alice's task
        self.assertEqual(r.status_code, 403)
        self.homepage.refresh_from_db()
        self.assertEqual(self.homepage.status, S.IN_PROGRESS)
        self.assertFalse(TaskEvent.objects.exists())
