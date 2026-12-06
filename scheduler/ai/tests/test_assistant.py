"""Tests for Orion 5.1's assistant features: estimate accuracy, slip warnings, client
updates, describe-a-task, plan from a brief, Gantt report triage, standup summary."""
import json
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from ai import insights, signals
from ai.assistant import AssistantService
from ai.services import AISettingsService
from common.errors import InvalidProject, NotAllowed
from projects.models import ClientUpdate, Project
from tasks.container import task_service
from tasks.models import GanttReport, Task, TaskEvent, TaskEventKind, TaskStatus

from .test_ai import TODAY, FakeModel, make, task


def worked(project, title, user, planned, actual, done_days_ago=3):
    """A finished task that took `actual` days against an estimate of `planned`."""
    t = task(project, title, days=planned, assignee=user, status=TaskStatus.COMPLETE)
    done = timezone.now() - timedelta(days=done_days_ago)
    TaskEvent.objects.create(project=project, task=t, actor=user, kind=TaskEventKind.IN_PROGRESS,
                             created_at=done - timedelta(days=actual - 1))
    TaskEvent.objects.create(project=project, task=t, actor=user, kind=TaskEventKind.DONE, created_at=done)
    return t


class Base(TestCase):
    def setUp(self):
        self.pm = make("pam", Role.PROJECT_MANAGER)
        self.bo = make("bo")
        self.ana = make("ana")
        self.acme = make("acme", Role.CLIENT)
        self.project = Project.objects.create(name="Website", start_date=TODAY - timedelta(days=20),
                                              owner=self.acme)
        self.project.members.set([self.pm, self.bo, self.ana])

    def svc(self, fake=None):
        return AssistantService(task_service=task_service(), ask=fake or FakeModel())

    def connect(self, user):
        AISettingsService().save_model(user, "openai", "gpt-test", api_key="sk-test-0000")


class EstimateTests(Base):
    def test_ratio_and_trust(self):
        for i in range(3):
            worked(self.project, f"Page {i}", self.bo, planned=2, actual=3)
        worked(self.project, "Logo", self.ana, planned=4, actual=4)
        rows = {r.username: r for r in signals.estimate_accuracy([self.bo, self.ana])}
        self.assertTrue(rows["bo"].trusted)
        self.assertAlmostEqual(rows["bo"].ratio, 1.5)
        self.assertIn("50% longer", rows["bo"].summary)
        self.assertFalse(rows["ana"].trusted)
        self.assertEqual(rows["ana"].usable_ratio, 1.0)

    def test_scope_check_uses_it(self):
        for i in range(3):
            worked(self.project, f"Page {i}", self.bo, planned=2, actual=4)
        task(self.project, "Big", days=10, assignee=self.bo)
        adv = self.svc().check_scope(self.pm, self.project.pk, use_ai=False)
        self.assertEqual(adv.data.remaining, 20)
        self.assertTrue(any("bo +100%" in n for n in adv.data.notes))


class SlipTests(Base):
    def schedule(self):
        task_service()._reschedule(self.project.pk)
        return list(Task.objects.filter(project=self.project).prefetch_related("depends_on"))

    def test_overdue_critical_task_pushes_project_and_dependents(self):
        a = task(self.project, "Build API", days=5, assignee=self.bo, start=self.project.start_date)
        b = task(self.project, "Launch", days=1, deps=[a], start=self.project.start_date)
        warnings = signals.slip_warnings(self.schedule(), [self.bo, self.ana])
        w = warnings[0]
        self.assertEqual(w.task, a)
        self.assertEqual(w.why, "overdue")
        self.assertGreater(w.project_delay_days, 0)
        self.assertEqual(w.downstream, ["Launch"])
        self.assertIn("ana", w.helpers)
        self.assertNotIn("bo", w.helpers)

    def test_slack_absorbs_delay(self):
        start = self.project.start_date
        long_one = task(self.project, "Long", days=40, start=start, status=TaskStatus.IN_PROGRESS)
        short = task(self.project, "Short late", days=1, start=TODAY - timedelta(days=3))
        warnings = {w.task.pk: w for w in signals.slip_warnings(self.schedule())}
        self.assertIn(short.pk, warnings)
        self.assertEqual(warnings[short.pk].project_delay_days, 0)
        self.assertNotIn(long_one.pk, warnings)

    def test_blocked_task_warns(self):
        t = task(self.project, "Copy", days=2, start=TODAY + timedelta(days=5))
        t.blocked_since, t.blocked_reason = timezone.now(), "waiting on client photos"
        t.save()
        warnings = signals.slip_warnings(self.schedule())
        self.assertEqual(warnings[0].why, "blocked")

    def test_team_member_cant_see_warnings(self):
        with self.assertRaises(NotAllowed):
            self.svc().slip_warnings(self.bo, self.project.pk)


class ClientUpdateTests(Base):
    def test_draft_has_no_names_and_posting_reaches_client(self):
        worked(self.project, "Homepage", self.bo, 2, 2, done_days_ago=1)
        task(self.project, "Pricing page", assignee=self.ana, status=TaskStatus.IN_PROGRESS)
        adv = self.svc().client_update_draft(self.pm, self.project.pk, use_ai=False)
        text = adv.data["text"]
        self.assertIn("Homepage", text)
        self.assertNotIn("bo", text.split())
        self.assertNotIn("ana", text.lower().split())
        bug = task(self.project, "Bug: crash on login", status=TaskStatus.COMPLETE)
        bug.kind = "bug"
        bug.save()
        TaskEvent.objects.create(project=self.project, task=bug, kind=TaskEventKind.DONE)
        text = self.svc().client_update_draft(self.pm, self.project.pk, use_ai=False).data["text"]
        self.assertNotIn("crash on login", text)
        self.assertIn("fixed 1 bug", text)
        self.client.force_login(self.pm)
        self.client.post(reverse("client-update", args=[self.project.pk]), {"text": "All good this week."})
        self.assertEqual(ClientUpdate.objects.get().text, "All good this week.")
        self.client.force_login(self.acme)
        self.assertContains(self.client.get(reverse("client-project", args=[self.project.pk])),
                            "All good this week.")

    def test_ai_draft_used_when_connected(self):
        self.connect(self.pm)
        adv = self.svc(FakeModel({"text": "Hello from the model."})).client_update_draft(self.pm, self.project.pk)
        self.assertTrue(adv.ai_used)
        self.assertEqual(adv.data["text"], "Hello from the model.")

    def test_rules(self):
        s = self.svc()
        with self.assertRaises(InvalidProject):
            s.post_client_update(self.pm, self.project.pk, "<script>alert(1)</script>")
        with self.assertRaises(NotAllowed):
            s.post_client_update(self.bo, self.project.pk, "hi")
        no_client = Project.objects.create(name="Internal", start_date=TODAY)
        no_client.members.add(self.pm)
        with self.assertRaises(InvalidProject):
            s.post_client_update(self.pm, no_client.pk, "hi")


class DescribeTaskTests(Base):
    def test_simple_reader(self):
        design = task(self.project, "Visual design", days=3)
        task_service()._reschedule(self.project.pk)
        design.refresh_from_db()
        fields = signals.parse_task_text("bo builds the pricing page after the visual design, 3 days",
                                         [self.bo, self.ana], [design], self.project.start_date)
        self.assertEqual(fields["assignee_id"], self.bo.pk)
        self.assertEqual(fields["depends_on_ids"], [design.pk])
        self.assertEqual((fields["end_date"] - fields["start_date"]).days + 1, 3)
        self.assertEqual(fields["title"], "Build the pricing page")
        self.assertGreater(fields["start_date"], design.scheduled_end)

    def test_bug_kind(self):
        fields = signals.parse_task_text("fix login crash 1 day", [], [], self.project.start_date)
        self.assertEqual(fields["kind"], "bug")

    def test_ai_answer_is_checked(self):
        self.connect(self.bo)
        other = Project.objects.create(name="Other", start_date=TODAY)
        stranger = task(other, "Elsewhere")
        fake = FakeModel({"title": "Pricing page", "duration_days": 2, "assignee_username": "acme",
                          "depends_on_ids": [stranger.pk], "kind": "task", "start_date": None})
        adv = self.svc(fake).describe_task(self.bo, self.project.pk, "pricing page for acme")
        self.assertTrue(adv.ai_used)
        self.assertIsNone(adv.data["assignee_id"])   # a client can't be assigned
        self.assertEqual(adv.data["depends_on_ids"], [])

    def test_page_prefills_the_form_without_saving(self):
        self.client.force_login(self.bo)
        r = self.client.post(reverse("describe-task", args=[self.project.pk]),
                             {"text": "ana writes the homepage copy, 2 days"}, follow=True)
        self.assertContains(r, "Check each field, then press Add task")
        self.assertContains(r, 'value="Write the homepage copy"')
        self.assertEqual(Task.objects.count(), 0)


class PlanTests(Base):
    def test_lines_without_ai(self):
        adv = self.svc().plan_from_brief(self.pm, self.project.pk,
                                         "Notes from the call with the client\n- Homepage design (3 days)\n- Build homepage 5d\n* Launch",
                                         use_ai=False)
        self.assertEqual([r["title"] for r in adv.data], ["Homepage design", "Build homepage", "Launch"])
        self.assertEqual([r["duration_days"] for r in adv.data], [3, 5, 1])

    def test_guessed_order_without_ai(self):
        adv = self.svc().plan_from_brief(self.pm, self.project.pk,
                                         "- Design loyalty screens 3d\n- Build loyalty screens 3d\n"
                                         "- Build points API 4d\n- Test loyalty flow 2d\n- Launch", use_ai=False)
        rows = {r["title"]: r for r in adv.data}
        self.assertEqual(rows["Build loyalty screens"]["depends_on_keys"], [rows["Design loyalty screens"]["key"]])
        self.assertEqual(rows["Test loyalty flow"]["depends_on_keys"], [rows["Build loyalty screens"]["key"]])
        self.assertEqual(rows["Launch"]["depends_on_keys"], [rows["Test loyalty flow"]["key"]])
        self.assertEqual(rows["Build points API"]["depends_on_keys"], [])
        self.assertGreater(rows["Launch"]["start_date"], rows["Test loyalty flow"]["end_date"])

    def test_ai_plan_loops_dropped_and_dates_ordered(self):
        self.connect(self.pm)
        fake = FakeModel({"tasks": [
            {"key": 1, "title": "Design", "duration_days": 3, "depends_on_keys": [2]},
            {"key": 2, "title": "Build", "duration_days": 4, "depends_on_keys": [1], "assignee": "bo"},
            {"key": 3, "title": "<b>bad</b>", "duration_days": 1, "depends_on_keys": []},
            {"key": 4, "title": "Launch", "duration_days": 1, "depends_on_keys": [2, 99], "assignee": "acme"},
        ]})
        rows = {r["key"]: r for r in self.svc(fake).plan_from_brief(self.pm, self.project.pk, "brief").data}
        self.assertEqual(set(rows), {1, 2, 4})
        self.assertFalse(rows[1]["depends_on_keys"] and rows[2]["depends_on_keys"]
                         and 1 in rows[2]["depends_on_keys"] and 2 in rows[1]["depends_on_keys"])
        self.assertIsNone(rows[4]["assignee"])
        self.assertGreater(rows[4]["start_date"], rows[2]["end_date"])

    def test_add_ticked_tasks_through_the_page(self):
        self.client.force_login(self.pm)
        r = self.client.post(reverse("plan-from-brief", args=[self.project.pk]),
                             {"action": "draft", "brief": "Design 2d\nBuild 3d\nLaunch", "ai": "0"})
        draft = r.context["draft_json"]
        rows = json.loads(draft)
        rows[2]["depends_on_keys"] = [1, 2]  # Launch waits for both
        self.client.post(reverse("plan-from-brief", args=[self.project.pk]), {
            "action": "add", "draft": json.dumps(rows), "start": TODAY.isoformat(),
            "pick-1": "on", "title-1": "Design v2", "days-1": "2",
            "pick-3": "on", "title-3": "Launch", "days-3": "1"})   # Build unticked
        titles = dict(Task.objects.values_list("title", "pk"))
        self.assertEqual(set(titles), {"Design v2", "Launch"})
        launch = Task.objects.get(title="Launch")
        self.assertEqual([d.title for d in launch.depends_on.all()], ["Design v2"])

    def test_team_member_cant_plan(self):
        self.client.force_login(self.bo)
        self.assertEqual(self.client.get(reverse("plan-from-brief", args=[self.project.pk])).status_code, 403)


class TriageTests(Base):
    def test_named_task_moved_by_dependency_is_the_cause(self):
        qa = task(self.project, "QA pass", days=10, start=self.project.start_date)
        launch = task(self.project, "Launch site", days=1, deps=[qa], start=self.project.start_date)
        task_service()._reschedule(self.project.pk)
        report = GanttReport.objects.create(project=self.project, reporter=self.acme,
                                            message="Launch should be much earlier")
        adv = self.svc().triage_reports(self.pm, self.project.pk, use_ai=False)
        causes = adv.data[report.pk]["causes"]
        self.assertEqual(causes[0].task, launch)
        self.assertIn("waits for “QA pass”", " ".join(causes[0].reasons))

    def test_ai_ids_checked_and_page_shows_causes(self):
        self.connect(self.pm)
        t = task(self.project, "Homepage")
        report = GanttReport.objects.create(project=self.project, reporter=self.bo, message="looks off")
        fake = FakeModel({"reports": [{"report_id": report.pk, "task_ids": [t.pk, 99999],
                                       "explanation": "Homepage starts too late."}]})
        adv = self.svc(fake).triage_reports(self.pm, self.project.pk)
        self.assertEqual([c.task for c in adv.data[report.pk]["causes"]], [t])
        self.client.force_login(self.pm)
        r = self.client.get(reverse("project-gantt", args=[self.project.pk]) + "?triage=1&ai=0")
        self.assertContains(r, "Reports about this chart")

    def test_only_reviewers(self):
        with self.assertRaises(NotAllowed):
            self.svc().triage_reports(self.bo, self.project.pk)


class StandupSummaryTests(Base):
    def test_summary_page_without_ai(self):
        t = task(self.project, "Copy", assignee=self.bo, status=TaskStatus.IN_PROGRESS)
        t.blocked_since, t.blocked_reason = timezone.now() - timedelta(days=3), "waiting on photos"
        t.save()
        self.client.force_login(self.bo)
        r = self.client.get(reverse("standup-summary", args=[self.project.pk]) + "?ai=0")
        self.assertContains(r, "waiting on photos")
        self.assertContains(r, "Stuck:")

    def test_ai_summary(self):
        self.connect(self.bo)
        adv = self.svc(FakeModel({"summary": "All quiet."})).standup_summary(self.bo, self.project.pk)
        self.assertTrue(adv.ai_used)
        self.assertEqual(adv.data["text"], "All quiet.")

    def test_clients_turned_away(self):
        self.client.force_login(self.acme)
        self.assertEqual(self.client.get(reverse("standup-summary", args=[self.project.pk])).status_code, 403)


class InsightsAndMCPTests(Base):
    def test_insights_shows_warnings_and_estimates(self):
        self.client.force_login(self.pm)
        r = self.client.get(reverse("project-insights", args=[self.project.pk]))
        self.assertContains(r, "Early warnings")
        self.assertContains(r, "Estimate accuracy")
        self.assertContains(r, reverse("client-update", args=[self.project.pk]))

    def test_new_mcp_tools(self):
        _, token = AISettingsService().create_token(self.pm, "t")
        def call(name, args):
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            return self.client.post(reverse("mcp"), json.dumps(body), content_type="application/json",
                                    HTTP_AUTHORIZATION=f"Bearer {token}").json()["result"]
        for name in ("standup_summary", "slip_warnings", "client_progress", "triage_gantt_reports"):
            self.assertFalse(call(name, {"project_id": self.project.pk})["isError"], name)
        self.assertFalse(call("estimate_accuracy", {})["isError"])
        self.assertFalse(call("post_client_update", {"project_id": self.project.pk, "text": "Hi"})["isError"])
        self.assertEqual(ClientUpdate.objects.count(), 1)


class DemoSeedTests(TestCase):
    """seed_demo_agency builds a demo where every feature has something to show."""

    def test_seed_tells_each_projects_story(self):
        from io import StringIO

        from django.contrib.auth.models import User
        from django.core.management import call_command
        out = StringIO()
        call_command("seed_demo_agency", stdout=out)
        self.assertIn("orion_", out.getvalue())                      # MCP token printed
        s = AssistantService()
        sam, priya = User.objects.get(username="sam"), User.objects.get(username="priya")
        bluefin = Project.objects.get(name="Bluefin Coffee website (demo)")
        northwind = Project.objects.get(name="Northwind patient portal (demo)")
        self.assertEqual(s.check_scope(priya, bluefin.pk, use_ai=False).data.verdict, "within")
        self.assertEqual(s.slip_warnings(priya, bluefin.pk).data, [])
        self.assertTrue(s.suggest_dependencies(priya, bluefin.pk, use_ai=False).data)
        north = s.check_scope(sam, northwind.pk, use_ai=False).data
        self.assertEqual(north.verdict, "out")
        self.assertIn("gus", [b["username"] for b in north.bottlenecks])
        self.assertTrue(any(w.project_delay_days for w in s.slip_warnings(sam, northwind.pk).data))
        carol = {r.username: r for r in s.estimate_accuracy(sam)}["carol"]
        self.assertTrue(carol.trusted)
        self.assertGreater(carol.ratio, 1.3)
        locator = bluefin.tasks.get(title="Build store locator")
        self.assertEqual(s.suggest_assignees(priya, locator.pk, use_ai=False).data["candidates"][0]
                         .load.username, "bob")
        # Running it again without --reset changes nothing; with --reset it rebuilds.
        call_command("seed_demo_agency", stdout=StringIO())
        self.assertEqual(Project.objects.filter(name__endswith="(demo)").count(), 5)
        call_command("seed_demo_agency", reset=True, stdout=StringIO())
        self.assertEqual(Project.objects.filter(name__endswith="(demo)").count(), 5)
