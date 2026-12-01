"""Tests written from the Sprint 1 acceptance criteria (given / when / then)."""
from datetime import date, timedelta

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from config.asgi import application
from notifications.publisher import InMemoryPublisher
from projects.access import ProjectAccess
from projects.models import Project
from scheduling import Scheduler

from .models import Task, TaskStatus
from .repository import TaskRepository
from .services import NewTask, TaskService

User = get_user_model()
START = date(2026, 10, 19)  # the project's start date


def new_task(title, days=1, start=START, **kwargs) -> NewTask:
    return NewTask(title, start_date=start, end_date=start + timedelta(days=days - 1), **kwargs)


class Fixture(TransactionTestCase):
    """TransactionTestCase so transaction.on_commit() callbacks really run."""

    def setUp(self):
        self.alice = User.objects.create_user("alice", password="pw")
        self.bob = User.objects.create_user("bob", password="pw")
        self.outsider = User.objects.create_user("eve", password="pw")
        self.project = Project.objects.create(name="Website redesign", start_date=START)
        self.project.members.add(self.alice, self.bob)

        self.publisher = InMemoryPublisher()
        self.service = TaskService(TaskRepository(), Scheduler(), ProjectAccess(), self.publisher)


class Story1AddTask(Fixture):
    def test_new_task_is_placed_into_schedule(self):
        # Given a team member is on the site
        design = self.service.add_task(self.alice, self.project.pk, new_task("Design", days=3))
        # When they add a task that depends on another
        build = self.service.add_task(
            self.alice, self.project.pk,
            new_task("Build", days=2, depends_on_ids=[design.pk]),
        )
        # Then the graph puts it into the schedule
        self.assertEqual(design.scheduled_start, date(2026, 10, 19))
        self.assertEqual(build.scheduled_start, date(2026, 10, 22))
        self.assertEqual(build.scheduled_end, date(2026, 10, 23))
        # ...and other members are told the schedule changed
        self.assertEqual(self.publisher.events[-1].type, "schedule.changed")

    def test_outsider_cannot_add(self):
        from common.errors import NotAProjectMember
        with self.assertRaises(NotAProjectMember):
            self.service.add_task(self.outsider, self.project.pk, new_task("Sneaky"))

    def test_dependency_from_other_project_rejected(self):
        from common.errors import InvalidDependency
        other = Project.objects.create(name="Other", start_date=date(2026, 10, 19))
        foreign = Task.objects.create(project=other, title="Foreign")
        with self.assertRaises(InvalidDependency):
            self.service.add_task(self.alice, self.project.pk,
                                  new_task("Bad", depends_on_ids=[foreign.pk]))
        self.assertFalse(Task.objects.filter(title="Bad").exists())


    def test_new_task_is_not_started_and_keeps_its_dates(self):
        task = self.service.add_task(self.alice, self.project.pk,
                                     new_task("Copy", days=3, start=date(2026, 10, 21)))
        self.assertEqual(task.status, TaskStatus.TODO)
        self.assertEqual(task.get_status_display(), "Not started")
        self.assertEqual((task.scheduled_start, task.scheduled_end), (date(2026, 10, 21), date(2026, 10, 23)))
        self.assertEqual(task.duration_days, 3)
        self.assertFalse(task.moved_by_dependencies)

    def test_dependency_moves_task_later_and_keeps_its_length(self):
        design = self.service.add_task(self.alice, self.project.pk, new_task("Design", days=5))
        build = self.service.add_task(self.alice, self.project.pk,
                                      new_task("Build", days=2, depends_on_ids=[design.pk]))
        self.assertEqual(list(build.depends_on.all()), [design])  # dependencies saved
        self.assertEqual((build.scheduled_start, build.scheduled_end), (date(2026, 10, 24), date(2026, 10, 25)))
        self.assertTrue(build.moved_by_dependencies)

    def test_end_before_start_rejected(self):
        from common.errors import InvalidTask
        with self.assertRaises(InvalidTask):
            self.service.add_task(self.alice, self.project.pk,
                                  NewTask("Backwards", start_date=date(2026, 10, 22), end_date=date(2026, 10, 20)))
        self.assertFalse(Task.objects.exists())

    def test_start_before_project_start_rejected(self):
        from common.errors import InvalidTask
        with self.assertRaises(InvalidTask):
            self.service.add_task(self.alice, self.project.pk, new_task("Early", start=date(2026, 10, 1)))
        self.assertFalse(Task.objects.exists())

    def test_api_requires_name_and_dates(self):
        # Given a team member is on the site to add a new task
        client = APIClient()
        client.force_authenticate(self.alice)
        url = f"/api/projects/{self.project.pk}/tasks/"
        # When they submit it without a name, or without a duration estimate (dates)
        for body in ({"start_date": "2026-10-19", "end_date": "2026-10-20"},
                     {"title": "No dates"},
                     {"title": "No end", "start_date": "2026-10-19"}):
            r = client.post(url, body, format="json")
            # Then the system shows an error...
            self.assertEqual(r.status_code, 400, body)
        # ...and the task is not added to the schedule
        self.assertFalse(Task.objects.exists())


class Story2UpdateStatus(Fixture):
    def test_status_saved_and_broadcast(self):
        task = self.service.add_task(self.alice, self.project.pk,
                                     new_task("Write copy", assignee_id=self.bob.pk))
        # Given bob is viewing the schedule; when he marks it in progress
        self.service.update_status(self.bob, task.pk, TaskStatus.IN_PROGRESS)
        # Then it is saved...
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        # ...and reflected for every relevant member
        event = self.publisher.events[-1]
        self.assertEqual(event.type, "task.status_changed")
        self.assertEqual(event.data["status"], "in_progress")

    def test_same_status_does_not_broadcast(self):
        task = self.service.add_task(self.alice, self.project.pk,
                                     new_task("Write copy", assignee_id=self.bob.pk))
        before = len(self.publisher.events)
        self.service.update_status(self.bob, task.pk, TaskStatus.TODO)
        self.assertEqual(len(self.publisher.events), before)

    def test_only_the_assignee_can_change_status(self):
        # User Story 2 (Sprint 4) narrowed story 2: a team member can change the
        # status of their own tasks; managers and admins can change any.
        from common.errors import NotAllowed
        task = self.service.add_task(self.alice, self.project.pk,
                                     new_task("Write copy", assignee_id=self.alice.pk))
        with self.assertRaises(NotAllowed):
            self.service.update_status(self.bob, task.pk, TaskStatus.IN_PROGRESS)
        with self.assertRaises(NotAllowed):  # nor take the task first, then change it
            self.service.reassign(self.bob, task.pk, self.bob.pk)
        task.refresh_from_db()
        self.assertEqual((task.status, task.assignee), (TaskStatus.TODO, self.alice))


class ApiAndRealtime(Fixture):
    """End to end: REST call by one user -> WebSocket message to another."""

    def test_status_change_reaches_other_members_websocket(self):
        task = Task.objects.create(project=self.project, title="Launch", assignee=self.alice)

        async def scenario():
            communicator = WebsocketCommunicator(application, f"/ws/projects/{self.project.pk}/",
                                                 headers=[(b"origin", b"http://localhost")])
            communicator.scope["user"] = self.bob  # bob has the schedule open
            connected, _ = await communicator.connect()
            assert connected

            from asgiref.sync import sync_to_async

            @sync_to_async
            def alice_patches():
                client = APIClient()
                client.force_authenticate(self.alice)
                return client.patch(f"/api/tasks/{task.pk}/status/", {"status": "complete"},
                                    format="json")

            response = await alice_patches()
            message = await communicator.receive_json_from(timeout=2)
            await communicator.disconnect()
            return response, message

        response, message = async_to_sync(scenario)()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(message["type"], "task.status_changed")
        self.assertEqual(message["data"]["status"], "complete")

    def test_outsider_websocket_rejected(self):
        async def scenario():
            communicator = WebsocketCommunicator(application, f"/ws/projects/{self.project.pk}/",
                                                 headers=[(b"origin", b"http://localhost")])
            communicator.scope["user"] = self.outsider
            connected, _ = await communicator.connect()
            return connected

        self.assertFalse(async_to_sync(scenario)())

    def test_api_maps_errors_to_http(self):
        client = APIClient()
        client.force_authenticate(self.outsider)
        r = client.post(f"/api/projects/{self.project.pk}/tasks/", {"title": "x", "start_date": "2026-10-19", "end_date": "2026-10-19"},
                        format="json")
        self.assertEqual(r.status_code, 403)

        client.force_authenticate(self.alice)
        r = client.post(f"/api/projects/{self.project.pk}/tasks/", {"title": "Plan", "start_date": "2026-10-19", "end_date": "2026-10-21"},
                        format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["scheduled_start"], "2026-10-19")
        r = client.get(f"/api/projects/{self.project.pk}/tasks/")
        self.assertEqual([t["title"] for t in r.json()], ["Plan"])


class Story1SchedulePage(TestCase):
    """The "Add a task" form on /projects/<id>/ (plain TestCase: no real-time needed here)."""

    def setUp(self):
        self.alice = User.objects.create_user("alice", password="pw")
        self.outsider = User.objects.create_user("eve", password="pw")
        self.project = Project.objects.create(name="Website redesign", start_date=START)
        self.project.members.add(self.alice)
        self.url = reverse("project-schedule", args=[self.project.pk])
        self.client.force_login(self.alice)

    def submit(self, **fields):
        form = {"title": "Design", "start_date": "2026-10-19", "end_date": "2026-10-21"}
        form.update(fields)
        return self.client.post(self.url, form, follow=True)

    def test_added_task_appears_in_schedule_as_not_started(self):
        # Given a team member is on the site; when they add a new task
        response = self.submit()
        # Then it appears in the schedule list with status Not started
        self.assertContains(response, "Added “Design” to the schedule.")
        self.assertContains(response, "Not started")
        self.assertContains(response, "Oct 21")
        self.assertEqual(Task.objects.get().duration_days, 3)

    def test_dependencies_from_form_are_saved(self):
        self.submit()
        design = Task.objects.get()
        self.submit(title="Build", depends_on_ids=[design.pk])
        self.assertEqual(list(Task.objects.get(title="Build").depends_on.all()), [design])

    def test_missing_name_shows_error_and_adds_nothing(self):
        response = self.submit(title="")
        self.assertContains(response, "The task wasn")
        self.assertContains(response, "Give the task a name.")
        self.assertFalse(Task.objects.exists())

    def test_missing_dates_show_error_and_add_nothing(self):
        response = self.submit(start_date="", end_date="")
        self.assertContains(response, "Pick a start date.")
        self.assertContains(response, "Pick an end date.")
        self.assertFalse(Task.objects.exists())

    def test_end_before_start_shows_error_and_adds_nothing(self):
        response = self.submit(start_date="2026-10-22", end_date="2026-10-20")
        self.assertContains(response, "The end date can")
        self.assertFalse(Task.objects.exists())

    def test_non_member_cannot_see_schedule(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"title": "x"}).status_code, 403)

    def test_home_links_to_project_schedule(self):
        self.assertContains(self.client.get(reverse("home")), self.url)


class PMStoryCriticalPath(Fixture):
    """PM story: dependency graph -> cycle detection, task ordering, critical path."""

    def setUp(self):
        super().setUp()
        from accounts.models import Profile, Role
        self.carol = User.objects.create_user("carol", password="pw")  # the project manager
        Profile.objects.create(user=self.carol, role=Role.PROJECT_MANAGER)
        self.project.members.add(self.carol)

        add = lambda title, days, deps=(): self.service.add_task(
            self.alice, self.project.pk, new_task(title, days=days, depends_on_ids=list(deps)))
        self.design = add("Design", 2)                                  # Oct 19-20
        self.db = add("Database", 5)                                    # Oct 19-23
        self.api = add("API", 3, [self.design.pk, self.db.pk])          # Oct 24-26

    def refresh(self):
        for task in (self.design, self.db, self.api):
            task.refresh_from_db()

    def test_committing_tasks_calculates_ordering_and_critical_path(self):
        # Given a schedule with more than one task; when a team member commits tasks
        self.refresh()
        # Then every task gets its slack, and the ones that delay the project are critical
        self.assertEqual((self.design.slack_days, self.design.is_critical), (3, False))
        self.assertEqual((self.db.slack_days, self.db.is_critical), (0, True))
        self.assertEqual((self.api.slack_days, self.api.is_critical), (0, True))
        # ...and the PM sees the task ordering and critical path
        report = self.service.risk_report(self.carol, self.project.pk)
        self.assertEqual(report.order[-1], self.api)
        self.assertEqual(report.critical_path, [self.db, self.api])
        self.assertEqual(report.project_end, date(2026, 10, 26))

    def test_cycle_is_flagged_and_schedule_left_unchanged(self):
        before = len(self.publisher.events)
        # When a dependency is committed that creates a cycle (Design waits for API)
        from common.errors import InvalidDependency
        with self.assertRaises(InvalidDependency) as ctx:
            self.service.set_dependencies(self.alice, self.design.pk, [self.api.pk])
        # Then the circular dependency is flagged, naming the tasks in the loop...
        self.assertIn("Circular dependency", str(ctx.exception))
        self.assertIn("Design", str(ctx.exception))
        self.assertIn("API", str(ctx.exception))
        self.assertNotIn("Database", str(ctx.exception))  # depends on nothing in the loop
        # ...and nothing is recalculated: the dependency isn't saved, the dates and
        # critical path are the last valid ones, and nobody is told the schedule changed
        self.refresh()
        self.assertEqual(list(self.design.depends_on.all()), [])
        self.assertEqual(self.design.scheduled_start, date(2026, 10, 19))
        self.assertEqual((self.design.slack_days, self.api.is_critical), (3, True))
        self.assertEqual(len(self.publisher.events), before)

    def test_changing_dependencies_recalculates_critical_path(self):
        # API now waits only for Design: Design -> API (5 days) ties with Database
        # (5 days), so Design loses its slack and joins the critical path
        self.service.set_dependencies(self.alice, self.api.pk, [self.design.pk])
        report = self.service.risk_report(self.carol, self.project.pk)
        self.assertEqual(set(report.critical_path), {self.design, self.db, self.api})
        self.assertEqual(report.project_end, date(2026, 10, 23))
        self.assertEqual(self.publisher.events[-1].data["reason"], "dependencies_changed")

    def test_only_project_managers_and_admins_see_risk(self):
        from common.errors import NotAllowed
        with self.assertRaises(NotAllowed):
            self.service.risk_report(self.alice, self.project.pk)

    def test_risk_api(self):
        client = APIClient()
        url = f"/api/projects/{self.project.pk}/risk/"
        client.force_authenticate(self.alice)  # team member
        self.assertEqual(client.get(url).status_code, 403)

        client.force_authenticate(self.carol)
        body = client.get(url).json()
        self.assertEqual(body["critical_path"], [self.db.pk, self.api.pk])
        self.assertEqual(body["project_end"], "2026-10-26")
        self.assertEqual(len(body["order"]), 3)
        self.assertEqual(body["tasks"][-1]["is_critical"], True)

    def test_dependencies_api_rejects_cycle(self):
        client = APIClient()
        client.force_authenticate(self.alice)
        r = client.put(f"/api/tasks/{self.design.pk}/dependencies/",
                       {"depends_on_ids": [self.api.pk]}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Circular dependency", r.json()["detail"])

    def test_schedule_page_shows_slack_to_project_managers_only(self):
        url = reverse("project-schedule", args=[self.project.pk])
        self.client.force_login(self.carol)
        self.assertContains(self.client.get(url), "Critical")
        self.client.force_login(self.alice)
        self.assertNotContains(self.client.get(url), "<th>Slack</th>")


class PMStoryDependenciesPage(TestCase):
    """The "Edit dependencies" form on /projects/<id>/, where a cycle can be tried from the UI."""

    def setUp(self):
        self.alice = User.objects.create_user("alice", password="pw")
        self.project = Project.objects.create(name="Website redesign", start_date=START)
        self.project.members.add(self.alice)
        self.url = reverse("project-schedule", args=[self.project.pk])
        self.client.force_login(self.alice)

    def add(self, title, days=1, deps=()):
        self.client.post(self.url, {"title": title, "start_date": "2026-10-19",
                                    "end_date": (START + timedelta(days=days - 1)).isoformat(),
                                    "depends_on_ids": list(deps)})
        return Task.objects.get(title=title)

    def edit(self, task, deps):
        return self.client.post(self.url, {"deps-task_id": task.pk,
                                           "deps-depends_on_ids": [d.pk for d in deps]}, follow=True)

    def test_card_hidden_until_there_are_two_tasks(self):
        self.add("Design")
        self.assertNotContains(self.client.get(self.url), "Edit dependencies")
        self.add("Build")
        self.assertContains(self.client.get(self.url), "Edit dependencies")

    def test_changing_dependencies_reschedules(self):
        design, build = self.add("Design", days=3), self.add("Build")
        response = self.edit(build, [design])
        self.assertContains(response, "Updated what “Build” depends on.")
        build.refresh_from_db()
        self.assertEqual(list(build.depends_on.all()), [design])
        self.assertEqual(build.scheduled_start, date(2026, 10, 22))  # after Design's 3 days

    def test_cycle_is_flagged_on_the_page_and_nothing_changes(self):
        design = self.add("Design")
        build = self.add("Build", deps=[design.pk])
        # When Design is made to wait for Build, which already waits for Design
        response = self.edit(design, [build])
        # Then the page flags the circular dependency...
        self.assertContains(response, "The dependencies weren")
        self.assertContains(response, "Circular dependency: Design → Build → Design")
        self.assertNotContains(response, "The task wasn")  # the Add a task form isn't affected
        # ...and the dependency isn't saved
        self.assertEqual(list(design.depends_on.all()), [])


class GanttStory(TestCase):
    """Gantt story, from its test conditions:

    Precondition: Seth is logged in and on the Website Redesign schedule.
      1. Click "Gantt chart."  A chart shows one bar per task, in dependency order.
    Precondition: client2 is logged into their dashboard and can also view the
      Gantt chart, but not edit it.
      The system displays the chart but does not allow them to interact with it.
    And when the chart looks wrong, either of them can report it to the scrum master.

    client2 owns the project (client dashboard story): they're not a member,
    so they see the chart on /dashboard/<id>/, without assignees.
    """

    def setUp(self):
        from accounts.models import Profile, Role
        self.seth = User.objects.create_user("seth", password="pw")          # team member
        self.client2 = User.objects.create_user("client2", password="pw")
        Profile.objects.create(user=self.client2, role=Role.CLIENT)
        self.scrum = User.objects.create_user("sam", password="pw")          # project manager
        Profile.objects.create(user=self.scrum, role=Role.PROJECT_MANAGER)
        self.outsider = User.objects.create_user("eve", password="pw")
        self.project = Project.objects.create(name="Website Redesign", start_date=START,
                                              owner=self.client2)
        self.project.members.add(self.seth, self.scrum)

        self.publisher = InMemoryPublisher()
        self.service = TaskService(TaskRepository(), Scheduler(), ProjectAccess(), self.publisher)
        add = lambda title, days, deps=(), **kw: self.service.add_task(
            self.seth, self.project.pk, new_task(title, days=days, depends_on_ids=list(deps), **kw))
        # Created in this order on purpose: "Wireframes" is made to wait for
        # "Content", created after it, so id order isn't dependency order.
        self.wireframes = add("Wireframes", 3, assignee_id=self.seth.pk)   # Oct 19-21
        self.content = add("Content", 2)                                   # Oct 19-20
        self.build = add("Build", 4, [self.wireframes.pk])
        self.service.set_dependencies(self.seth, self.wireframes.pk, [self.content.pk])
        # Wireframes Oct 21-23 now, Build Oct 24-27

        self.schedule_url = reverse("project-schedule", args=[self.project.pk])
        self.gantt_url = reverse("project-gantt", args=[self.project.pk])
        self.dashboard_url = reverse("client-project", args=[self.project.pk])
        self.client_report_url = reverse("client-gantt-report", args=[self.project.pk])

    def chart_titles(self, response):
        return [row.task.title for row in response.context["chart"].rows]

    @staticmethod
    def chart_html(response):
        html = response.content.decode()
        return html[html.index('id="gantt"'):html.index('id="gantt-report"')]

    # ---- Seth (team member) ------------------------------------------
    def test_seth_clicks_gantt_chart_and_sees_one_bar_per_task_in_dependency_order(self):
        # Given Seth is logged in and on the Website Redesign schedule
        self.client.force_login(self.seth)
        schedule = self.client.get(self.schedule_url)
        # When he clicks "Gantt chart"
        self.assertContains(schedule, f'href="{self.gantt_url}">Gantt chart</a>')
        response = self.client.get(self.gantt_url)
        # Then a chart shows one bar per task...
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode().count('class="gantt-bar'), 3)
        # ...in dependency order: every task after the tasks it depends on
        self.assertEqual(self.chart_titles(response), ["Content", "Wireframes", "Build"])

    def test_chart_shows_dates_task_names_and_assignees(self):
        self.client.force_login(self.seth)
        response = self.client.get(self.gantt_url)
        self.assertContains(response, "Wireframes")
        self.assertContains(response, "seth · Not started")
        self.assertContains(response, "Unassigned")
        self.assertContains(response, "Oct 21 – Oct 23 (3 days)")
        self.assertContains(response, "Oct 24 – Oct 27 (4 days)")
        self.assertContains(response, "Oct 19, 2026 – Oct 27, 2026 · 9 days")

    def test_bars_sit_on_their_dates(self):
        self.client.force_login(self.seth)
        rows = {r.task.title: r for r in self.client.get(self.gantt_url).context["chart"].rows}
        # 9-day timeline: Content is days 0-1, Wireframes days 2-4, Build days 5-8
        self.assertEqual((rows["Content"].left, rows["Content"].width), ("0.000%", "22.222%"))
        self.assertEqual((rows["Wireframes"].left, rows["Wireframes"].width), ("22.222%", "33.333%"))
        self.assertEqual((rows["Build"].left, rows["Build"].width), ("55.556%", "44.444%"))

    def test_chart_updates_after_a_change(self):
        self.service.set_dependencies(self.seth, self.wireframes.pk, [])  # no longer waits
        self.client.force_login(self.seth)
        self.assertContains(self.client.get(self.gantt_url), "Oct 19 – Oct 21 (3 days)")

    def test_team_chart_has_nothing_to_click_either(self):
        self.client.force_login(self.seth)
        chart = self.chart_html(self.client.get(self.gantt_url))
        for control in ("<a ", "<button", "<form", "<input", "<select"):
            self.assertNotIn(control, chart)

    def test_outsider_cannot_see_the_chart(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.gantt_url).status_code, 403)

    # ---- client2 (client who owns the project) ------------------------
    def test_client_sees_the_chart_on_their_dashboard(self):
        # Given client2 is logged into their dashboard
        self.client.force_login(self.client2)
        self.assertRedirects(self.client.get(reverse("home")), reverse("client-dashboard"),
                             target_status_code=302)  # -> their only project
        response = self.client.get(self.dashboard_url)
        # Then the chart is displayed: one bar per task, in dependency order, with dates
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.chart_titles(response), ["Content", "Wireframes", "Build"])
        self.assertEqual(response.content.decode().count('class="gantt-bar'), 3)
        self.assertContains(response, "Oct 21 – Oct 23 (3 days)")
        self.assertContains(response, "You can view this chart but not change it.")

    def test_client_cannot_interact_with_the_chart(self):
        self.client.force_login(self.client2)
        chart = self.chart_html(self.client.get(self.dashboard_url))
        # Nothing to click or edit inside the chart...
        for control in ("<a ", "<button", "<form", "<input", "<select"):
            self.assertNotIn(control, chart)
        # ...and the team's internal details stay hidden: no assignees, no critical marking
        self.assertNotIn("seth", chart)
        self.assertNotIn("Unassigned", chart)
        self.assertNotIn("critical", chart)

    def test_client_opening_the_team_chart_goes_to_their_dashboard(self):
        self.client.force_login(self.client2)
        self.assertRedirects(self.client.get(self.gantt_url), self.dashboard_url)

    def test_client_cannot_edit_through_the_pages_or_the_api(self):
        self.client.force_login(self.client2)
        self.client.post(self.schedule_url, {"title": "Sneaky", "start_date": "2026-10-19",
                                             "end_date": "2026-10-19"})
        self.client.post(self.schedule_url, {"deps-task_id": self.build.pk,
                                             "deps-depends_on_ids": []})
        api = APIClient()
        api.force_authenticate(self.client2)
        self.assertEqual(api.post(f"/api/projects/{self.project.pk}/tasks/",
                                  {"title": "Sneaky", "start_date": "2026-10-19",
                                   "end_date": "2026-10-19"}, format="json").status_code, 403)
        self.assertEqual(api.patch(f"/api/tasks/{self.build.pk}/status/",
                                   {"status": "complete"}, format="json").status_code, 403)
        self.assertEqual(api.put(f"/api/tasks/{self.build.pk}/dependencies/",
                                 {"depends_on_ids": []}, format="json").status_code, 403)
        # Nothing changed
        self.build.refresh_from_db()
        self.assertEqual(self.build.status, TaskStatus.TODO)
        self.assertEqual(list(self.build.depends_on.all()), [self.wireframes])
        self.assertFalse(Task.objects.filter(title="Sneaky").exists())

    def test_client_cannot_see_another_clients_chart(self):
        from accounts.models import Profile, Role
        other = User.objects.create_user("client3", password="pw")
        Profile.objects.create(user=other, role=Role.CLIENT)
        self.client.force_login(other)
        response = self.client.get(self.dashboard_url, follow=True)
        self.assertContains(response, "out of scope for your permissions")
        self.assertNotContains(response, "Wireframes")

    def test_clients_are_never_offered_as_assignees(self):
        self.project.members.add(self.client2)  # e.g. added before they became a client
        self.client.force_login(self.seth)
        form = self.client.get(self.schedule_url).context["form"]
        self.assertNotIn(self.client2.pk, [pk for pk, _ in form.fields["assignee_id"].choices])

    # ---- Reporting a wrong chart to the scrum master ------------------
    def test_client_reports_a_wrong_chart_and_the_scrum_master_sees_it(self):
        # Given the chart is displayed to client2; when it looks wrong and they report it
        self.client.force_login(self.client2)
        response = self.client.post(self.client_report_url,
                                    {"message": "Build should finish on Oct 30"}, follow=True)
        # Then it's sent to the scrum master...
        self.assertRedirects(response, self.dashboard_url)
        self.assertContains(response, "Your report was sent to the project")
        # ...who sees it on the team's chart and a notice on the schedule
        self.client.force_login(self.scrum)
        gantt = self.client.get(self.gantt_url)
        self.assertContains(gantt, "Build should finish on Oct 30")
        self.assertContains(gantt, "client2")
        self.assertContains(self.client.get(self.schedule_url),
                            "1 open report that the Gantt chart looks wrong")

    def test_team_member_can_report_too(self):
        self.client.force_login(self.seth)
        response = self.client.post(self.gantt_url, {"message": "Content is missing its assignee"},
                                    follow=True)
        self.assertContains(response, "Your report was sent")
        self.assertNotContains(response, "Reports about this chart")  # only the scrum master's inbox
        self.assertEqual(self.service.open_gantt_reports(self.scrum, self.project.pk)[0].reporter,
                         self.seth)

    def test_empty_report_is_rejected(self):
        self.client.force_login(self.client2)
        response = self.client.post(self.client_report_url, {"message": "   "})
        self.assertContains(response, "The report wasn")
        self.client.force_login(self.seth)
        self.assertContains(self.client.post(self.gantt_url, {"message": ""}), "The report wasn")
        self.assertEqual(self.service.open_gantt_reports(self.scrum, self.project.pk), [])

    def test_client_cannot_report_on_a_project_they_dont_own(self):
        from accounts.models import Profile, Role
        other = User.objects.create_user("client3", password="pw")
        Profile.objects.create(user=other, role=Role.CLIENT)
        self.client.force_login(other)
        response = self.client.post(self.client_report_url, {"message": "Dates are off"}, follow=True)
        self.assertContains(response, "out of scope for your permissions")
        self.assertEqual(self.service.open_gantt_reports(self.scrum, self.project.pk), [])

    def test_report_tells_a_watching_scrum_master_straight_away(self):
        from clients.services import ClientDashboardService
        clients = ClientDashboardService(task_service=self.service)
        with self.captureOnCommitCallbacks(execute=True):
            report = clients.report_gantt_problem(self.client2, self.project.pk, "Dates are off")
        self.assertEqual(self.publisher.events[-1].type, "gantt.reported")
        self.assertEqual(self.publisher.events[-1].data, {"report_id": report.pk})

    def test_scrum_master_resolves_a_report(self):
        report = self.service.file_gantt_report(self.project.pk, self.client2, "Dates are off")
        self.client.force_login(self.scrum)
        url = reverse("resolve-gantt-report", args=[self.project.pk, report.pk])
        self.assertContains(self.client.post(url, follow=True), "Marked client2’s report as resolved.")
        self.assertEqual(self.service.open_gantt_reports(self.scrum, self.project.pk), [])

    def test_only_project_managers_read_or_resolve_reports(self):
        from common.errors import NotAllowed, NotAProjectMember
        report = self.service.file_gantt_report(self.project.pk, self.client2, "Dates are off")
        with self.assertRaises(NotAllowed):
            self.service.open_gantt_reports(self.seth, self.project.pk)
        with self.assertRaises(NotAProjectMember):
            self.service.open_gantt_reports(self.client2, self.project.pk)
        url = reverse("resolve-gantt-report", args=[self.project.pk, report.pk])
        for user in (self.seth, self.client2):
            self.client.force_login(user)
            self.assertEqual(self.client.post(url).status_code, 403)
        report.refresh_from_db()
        self.assertIsNone(report.resolved_at)


class GanttLayout(TestCase):
    """tasks/gantt.py: dates -> bar positions. No database needed."""

    def stub(self, start, end):
        from types import SimpleNamespace
        return SimpleNamespace(scheduled_start=start, scheduled_end=end)

    def test_today_line_only_when_today_is_on_the_chart(self):
        from .gantt import build_chart
        tasks = [self.stub(date(2026, 10, 19), date(2026, 10, 28))]  # 10 days
        self.assertEqual(build_chart(tasks, date(2026, 10, 19)).today_left, "5.000%")
        self.assertIsNone(build_chart(tasks, date(2026, 11, 2)).today_left)

    def test_daily_ticks_for_short_charts_weekly_for_long_ones(self):
        from .gantt import build_chart
        short = build_chart([self.stub(date(2026, 10, 19), date(2026, 10, 25))], START)
        self.assertEqual(len(short.ticks), 7)
        long = build_chart([self.stub(date(2026, 10, 19), date(2026, 12, 13))], START)  # 8 weeks
        self.assertEqual(len(long.ticks), 8)

    def test_no_tasks(self):
        from .gantt import build_chart
        chart = build_chart([], START)
        self.assertEqual((chart.rows, chart.days, chart.today_left), ([], 0, None))


class StatusDashboardExtras(Fixture):
    """User Story 2 rules the TC2 tests don't cover (see tasks/test_status_dashboard.py)."""

    def test_pm_who_is_not_on_the_project_gets_403(self):
        from accounts.models import Profile, Role
        pm = User.objects.create_user("other_pm", password="pw")
        Profile.objects.create(user=pm, role=Role.PROJECT_MANAGER)
        self.client.force_login(pm)
        response = self.client.get(reverse("project-dashboard", args=[self.project.pk]))
        self.assertEqual(response.status_code, 403)

    def test_api_also_refuses_a_non_assignee(self):
        task = Task.objects.create(project=self.project, title="Launch", assignee=self.alice)
        client = APIClient()
        client.force_authenticate(self.bob)
        response = client.patch(f"/api/tasks/{task.pk}/status/", {"status": "complete"}, format="json")
        self.assertEqual(response.status_code, 403)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.TODO)

    def test_admin_site_cannot_change_status_without_the_log(self):
        from django.contrib import admin
        model_admin = admin.site._registry[Task]
        for field in ("status", "assignee", "blocked_since", "blocked_reason"):
            self.assertIn(field, model_admin.readonly_fields)
