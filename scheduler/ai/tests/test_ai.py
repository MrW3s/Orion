"""Tests for Orion 5.0's AI features: insights, the advisor (with a fake model),
Settings > AI model / MCP access, the insights pages, and the MCP server."""
import json
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Availability, Profile, Role
from ai import insights, llm
from ai.advisor import AdvisorService
from ai.models import AccessToken, AIModelConfig
from ai.services import AISettingsService
from common.errors import NotAllowed
from projects.models import Project
from tasks.container import task_service
from tasks.models import Task, TaskEvent, TaskEventKind, TaskStatus

TODAY = timezone.localdate()


def make(username, role=Role.TEAM_MEMBER, availability=Availability.AVAILABLE, department=""):
    u = User.objects.create_user(username, password="pw", first_name=username.title())
    Profile.objects.create(user=u, role=role, availability=availability, department=department)
    return u


def task(project, title, days=2, assignee=None, status=TaskStatus.TODO, start=None, deps=()):
    t = Task.objects.create(project=project, title=title, duration_days=days, assignee=assignee,
                            status=status, planned_start=start or project.start_date)
    t.depends_on.set(deps)
    return t


def finished(project, title, user, days=5, ago_days=7):
    t = task(project, title, days=days, assignee=user, status=TaskStatus.COMPLETE)
    TaskEvent.objects.create(project=project, task=t, actor=user, kind=TaskEventKind.DONE,
                             created_at=timezone.now() - timedelta(days=ago_days))
    return t


class FakeModel:
    """Stands in for llm.ask: returns a canned answer, or raises."""

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def __call__(self, conf, system, prompt, schema, tool):
        self.calls.append((tool, prompt))
        if self.error:
            raise llm.LLMError(self.error)
        return self.answer


class Base(TestCase):
    def setUp(self):
        self.pm = make("pam", Role.PROJECT_MANAGER)
        self.ana = make("ana", department="Design")
        self.bo = make("bo")
        self.cy = make("cy", availability=Availability.UNAVAILABLE)
        self.client_user = make("acme", Role.CLIENT)
        self.project = Project.objects.create(name="Website", start_date=TODAY)
        self.project.members.set([self.pm, self.ana, self.bo, self.cy])
        self.history = Project.objects.create(name="Old site", start_date=TODAY - timedelta(days=60))
        self.history.members.set([self.ana, self.bo])

    def connect_model(self, user):
        AISettingsService().save_model(user, "anthropic", "claude-test", api_key="sk-secret-1234")


# ------------------------------------------------------------------ insights
class PaceTests(Base):
    def test_default_pace_scaled_by_availability(self):
        limited = make("lim", availability=Availability.LIMITED)
        loads = {m.username: m for m in insights.member_loads([self.bo, limited, self.cy])}
        self.assertEqual(loads["bo"].pace, insights.NOMINAL_PACE)
        self.assertEqual(loads["bo"].pace_source, "default")
        self.assertEqual(loads["lim"].pace, insights.NOMINAL_PACE / 2)
        self.assertEqual(loads["cy"].pace, 0)

    def test_pace_from_history(self):
        for i in range(4):
            finished(self.history, f"Page {i}", self.ana, days=3)  # 12 task-days in 6 weeks
        load = insights.member_loads([self.ana])[0]
        self.assertEqual(load.pace_source, "history")
        self.assertAlmostEqual(load.pace, 12 / insights.PACE_WINDOW_WEEKS)

    def test_reopened_tasks_do_not_count(self):
        for i in range(3):
            t = finished(self.history, f"Page {i}", self.ana)
        t.status = TaskStatus.TODO
        t.save()
        self.assertEqual(insights.member_loads([self.ana])[0].pace_source, "default")

    def test_open_work_counts_in_progress_as_half(self):
        task(self.project, "A", days=4, assignee=self.bo)
        task(self.project, "B", days=4, assignee=self.bo, status=TaskStatus.IN_PROGRESS)
        task(self.history, "C", days=2, assignee=self.bo)
        load = insights.member_loads([self.bo], self.project.pk)[0]
        self.assertEqual(load.open_days, 8)
        self.assertEqual(load.open_days_here, 6)


class ScopeTests(Base):
    def members(self):
        return [self.ana, self.bo, self.cy]

    def test_within_scope(self):
        task(self.project, "Design", days=5, assignee=self.ana)
        self.project.deadline = TODAY + timedelta(days=60)
        r = insights.scope_check(self.project, self.members(), list(self.project.tasks.all()))
        self.assertEqual(r.verdict, "within")
        self.assertGreater(r.days_to_spare, 7)

    def test_out_of_scope_and_bottleneck(self):
        task(self.project, "Huge build", days=40, assignee=self.bo)
        self.project.deadline = TODAY + timedelta(days=10)
        r = insights.scope_check(self.project, self.members(), list(self.project.tasks.all()))
        self.assertEqual(r.verdict, "out")
        self.assertLess(r.days_to_spare, 0)
        self.assertEqual([b["username"] for b in r.bottlenecks], ["bo"])

    def test_nobody_available(self):
        task(self.project, "A", days=3)
        r = insights.scope_check(self.project, [self.cy], list(self.project.tasks.all()))
        self.assertEqual(r.verdict, "no_capacity")

    def test_all_done(self):
        task(self.project, "A", status=TaskStatus.COMPLETE)
        r = insights.scope_check(self.project, self.members(), list(self.project.tasks.all()))
        self.assertEqual(r.verdict, "done")


class FitTests(Base):
    def test_fits_and_overcommits(self):
        deadline = TODAY + timedelta(days=27)  # 4 weeks
        fits = insights.new_project_fit([self.ana, self.bo], 20, TODAY, deadline)
        self.assertEqual(fits.verdict, "fits")
        task(self.history, "Busy", days=35, assignee=self.ana)
        task(self.history, "Busy too", days=35, assignee=self.bo)
        over = insights.new_project_fit([self.ana, self.bo], 20, TODAY, deadline)
        self.assertEqual(over.verdict, "overcommits")
        self.assertGreater(over.shortfall, 0)


class AssigneeTests(Base):
    def test_similar_work_and_free_time_win_unavailable_excluded(self):
        finished(self.history, "Homepage design mockups", self.ana)
        task(self.history, "Backlog", days=30, assignee=self.bo)
        t = task(self.project, "Pricing page design")
        cands = insights.assignee_candidates(t, [self.ana, self.bo, self.cy])
        self.assertEqual([c.load.username for c in cands], ["ana", "bo", "cy"])
        self.assertTrue(cands[-1].excluded)
        self.assertIn("Homepage design mockups", cands[0].similar)
        self.assertIn("in Design", cands[0].reasons)


class DependencyTests(Base):
    def test_phase_pattern_found_and_loops_never_suggested(self):
        design = task(self.project, "Design checkout flow")
        build = task(self.project, "Build checkout flow", start=TODAY + timedelta(days=3))
        test = task(self.project, "Test checkout flow", start=TODAY + timedelta(days=6))
        found = {(s.task.pk, s.depends_on.pk) for s in insights.dependency_candidates(
            list(Task.objects.filter(project=self.project).prefetch_related("depends_on")))}
        self.assertIn((build.pk, design.pk), found)
        self.assertIn((test.pk, build.pk), found)
        self.assertNotIn((test.pk, design.pk), found)  # implied by the other two
        self.assertNotIn((design.pk, test.pk), found)

    def test_existing_reverse_dependency_blocks_loop(self):
        design = task(self.project, "Design checkout flow")
        build = task(self.project, "Build checkout flow")
        design.depends_on.set([build])  # odd, but it's what the team saved
        found = insights.dependency_candidates(
            list(Task.objects.filter(project=self.project).prefetch_related("depends_on")))
        self.assertEqual(found, [])


# ------------------------------------------------------------------ advisor
class AdvisorTests(Base):
    def advisor(self, fake):
        return AdvisorService(task_service=task_service(), ask=fake)

    def test_ai_ranking_is_checked_against_the_real_candidates(self):
        self.connect_model(self.pm)
        t = task(self.project, "Pricing page")
        fake = FakeModel({"ranking": [{"user_id": 99999, "reason": "made up"},
                                      {"user_id": self.cy.pk, "reason": "unavailable"},
                                      {"user_id": self.bo.pk, "reason": "Has time"}],
                          "summary": "Bo has the most time."})
        adv = self.advisor(fake).suggest_assignees(self.pm, t.pk)
        self.assertTrue(adv.ai_used)
        names = [c.load.username for c in adv.data["candidates"]]
        self.assertEqual(names[0], "bo")
        self.assertEqual(adv.data["candidates"][0].ai_reason, "Has time")
        self.assertEqual(sorted(names), ["ana", "bo", "cy", "pam"])  # nobody invented, nobody lost
        self.assertNotIn("sk-secret-1234", fake.calls[0][1])  # the key never goes in the prompt

    def test_without_a_model_it_still_answers(self):
        t = task(self.project, "Pricing page")
        fake = FakeModel()
        adv = self.advisor(fake).suggest_assignees(self.pm, t.pk)
        self.assertFalse(adv.ai_used)
        self.assertIn("Settings", adv.ai_note)
        self.assertEqual(fake.calls, [])

    def test_model_error_falls_back(self):
        self.connect_model(self.pm)
        t = task(self.project, "Pricing page")
        adv = self.advisor(FakeModel(error="the API key was rejected")).suggest_assignees(self.pm, t.pk)
        self.assertFalse(adv.ai_used)
        self.assertIn("rejected", adv.ai_note)

    def test_team_members_cant_get_staffing_or_scope(self):
        t = task(self.project, "Pricing page")
        with self.assertRaises(NotAllowed):
            self.advisor(FakeModel()).suggest_assignees(self.bo, t.pk)
        with self.assertRaises(NotAllowed):
            self.advisor(FakeModel()).check_scope(self.bo, self.project.pk)

    def test_ai_dependencies_drop_loops_and_strangers(self):
        self.connect_model(self.bo)
        a = task(self.project, "Write copy")
        b = task(self.project, "Lay out page", deps=[a])
        other = task(self.history, "Elsewhere")
        fake = FakeModel({"dependencies": [
            {"task_id": a.pk, "depends_on_id": b.pk, "reason": "loop"},
            {"task_id": b.pk, "depends_on_id": other.pk, "reason": "other project"},
            {"task_id": b.pk, "depends_on_id": a.pk, "reason": "already there"},
            {"task_id": a.pk, "depends_on_id": a.pk, "reason": "self"},
        ]})
        adv = self.advisor(fake).suggest_dependencies(self.bo, self.project.pk)
        self.assertEqual(adv.data, [])

    def test_scope_explanation_doesnt_change_the_verdict(self):
        self.connect_model(self.pm)
        task(self.project, "Huge", days=60, assignee=self.bo)
        self.project.deadline = TODAY + timedelta(days=5)
        self.project.save()
        fake = FakeModel({"summary": "All good!", "actions": ["Move Huge to ana"]})
        adv = self.advisor(fake).check_scope(self.pm, self.project.pk)
        self.assertEqual(adv.data.verdict, "out")
        self.assertEqual(adv.actions, ["Move Huge to ana"])

    def test_apply_goes_through_task_rules(self):
        a = task(self.project, "A")
        b = task(self.project, "B", deps=[a])
        advisor = self.advisor(FakeModel())
        from common.errors import InvalidDependency, InvalidTask
        with self.assertRaises(InvalidDependency):
            advisor.add_dependency(self.bo, a.pk, b.pk)
        with self.assertRaises(InvalidTask):
            advisor.assign(self.pm, a.pk, self.client_user.pk)


# ------------------------------------------------------------------ settings
class SettingsPageTests(Base):
    def test_header_links_to_settings_not_change_password(self):
        self.client.force_login(self.bo)
        html = self.client.get(reverse("home")).content.decode()
        self.assertIn(f'href="{reverse("settings")}"', html)
        self.assertNotIn("Change password</span>", html)

    def test_old_password_address_redirects_to_settings(self):
        self.client.force_login(self.bo)
        self.assertRedirects(self.client.get("/password/"), reverse("settings") + "#password",
                             fetch_redirect_response=False)

    def test_wrong_current_password_shows_error_on_settings(self):
        self.client.force_login(self.bo)
        r = self.client.post(reverse("password-change"), {"old_password": "nope",
                                                          "new_password1": "Zx9!long-pass",
                                                          "new_password2": "Zx9!long-pass"})
        self.assertContains(r, "Your password wasn't changed", status_code=400)

    def test_profile_update(self):
        self.client.force_login(self.bo)
        self.client.post(reverse("settings-profile"), {"first_name": "Bo", "last_name": "Diddley",
                                                       "email": "bo@example.com"})
        self.bo.refresh_from_db()
        self.assertEqual(self.bo.email, "bo@example.com")

    def test_api_key_is_encrypted_and_never_shown(self):
        self.client.force_login(self.bo)
        self.client.post(reverse("settings-ai"), {"provider": "openai", "model": "gpt-test",
                                                  "api_key": "sk-supersecret-9876"})
        row = AIModelConfig.objects.get(user=self.bo)
        self.assertNotIn("supersecret", row.api_key_encrypted)
        html = self.client.get(reverse("settings")).content.decode()
        self.assertNotIn("supersecret", html)
        self.assertIn("••••9876", html)
        # blank key keeps the saved one
        self.client.post(reverse("settings-ai"), {"provider": "openai", "model": "gpt-other", "api_key": ""})
        self.assertIn("••••9876", self.client.get(reverse("settings")).content.decode())

    def test_bad_base_url_rejected(self):
        self.client.force_login(self.bo)
        r = self.client.post(reverse("settings-ai"), {"provider": "openai", "model": "m",
                                                      "base_url": "javascript:alert(1)"})
        self.assertContains(r, "must start with http", status_code=400)

    def test_test_connection_uses_the_saved_model(self):
        self.connect_model(self.bo)
        ok, text = AISettingsService().test(self.bo, tester=lambda conf: (conf.key == "sk-secret-1234", "ok"))
        self.assertTrue(ok)

    def test_client_sees_no_ai_sections(self):
        self.client.force_login(self.client_user)
        html = self.client.get(reverse("settings")).content.decode()
        self.assertIn('id="password"', html)
        self.assertNotIn('id="mcp"', html)
        self.assertEqual(self.client.post(reverse("settings-ai"), {"provider": "openai", "model": "x"}).status_code, 403)


class TokenTests(Base):
    def test_token_shown_once_and_stored_hashed(self):
        self.client.force_login(self.bo)
        html = self.client.post(reverse("settings-token-create"), {"name": "Claude Desktop"}).content.decode()
        row = AccessToken.objects.get(user=self.bo)
        raw = html.split('<div class="code">')[1].split("</div>")[0].strip()
        self.assertTrue(raw.startswith("orion_"))
        self.assertNotEqual(row.token_hash, raw)
        self.assertNotIn(raw, self.client.get(reverse("settings")).content.decode())

    def test_revoke_only_your_own(self):
        row, _ = AISettingsService().create_token(self.ana, "mine")
        self.client.force_login(self.bo)
        self.client.post(reverse("settings-token-revoke", args=[row.pk]))
        self.assertTrue(AccessToken.objects.filter(pk=row.pk).exists())


# ------------------------------------------------------------------ insights pages
class InsightsPageTests(Base):
    def test_pm_sees_scope_and_can_assign(self):
        t = task(self.project, "Pricing page")
        self.client.force_login(self.pm)
        r = self.client.get(reverse("project-insights", args=[self.project.pk]) + f"?task={t.pk}")
        self.assertContains(r, "Scope check")
        self.assertContains(r, "Who should do it?")
        self.client.post(reverse("insights-assign", args=[self.project.pk]),
                         {"task_id": t.pk, "user_id": self.ana.pk})
        t.refresh_from_db()
        self.assertEqual(t.assignee, self.ana)

    def test_task_from_another_project_is_refused(self):
        other = task(self.history, "Elsewhere")
        self.history.members.add(self.pm)
        self.client.force_login(self.pm)
        self.client.post(reverse("insights-assign", args=[self.project.pk]),
                         {"task_id": other.pk, "user_id": self.ana.pk})
        other.refresh_from_db()
        self.assertIsNone(other.assignee)

    def test_team_member_gets_dependencies_only(self):
        self.client.force_login(self.bo)
        r = self.client.get(reverse("project-insights", args=[self.project.pk]) + "?deps=1")
        self.assertContains(r, "Missing dependencies")
        self.assertNotContains(r, "Scope check")

    def test_outsiders_and_clients_turned_away(self):
        outsider = make("zed")
        for u in (outsider, self.client_user):
            self.client.force_login(u)
            self.assertEqual(self.client.get(reverse("project-insights", args=[self.project.pk])).status_code, 403)

    def test_deadline_and_capacity_pages(self):
        self.client.force_login(self.pm)
        self.client.post(reverse("insights-deadline", args=[self.project.pk]),
                         {"deadline": (TODAY + timedelta(days=30)).isoformat()})
        self.project.refresh_from_db()
        self.assertEqual(self.project.deadline, TODAY + timedelta(days=30))
        r = self.client.get(reverse("capacity"), {"work_days": 10, "start_date": TODAY.isoformat(),
                                                  "deadline": (TODAY + timedelta(days=30)).isoformat()})
        self.assertContains(r, "Fits")
        self.client.force_login(self.bo)
        self.assertEqual(self.client.get(reverse("capacity")).status_code, 403)

    def test_schedule_links_to_insights(self):
        self.client.force_login(self.bo)
        r = self.client.get(reverse("project-schedule", args=[self.project.pk]))
        self.assertContains(r, reverse("project-insights", args=[self.project.pk]))


# ------------------------------------------------------------------ MCP server
class MCPTests(Base):
    def setUp(self):
        super().setUp()
        _, self.pm_token = AISettingsService().create_token(self.pm, "test")
        _, self.bo_token = AISettingsService().create_token(self.bo, "test")

    def rpc(self, method, params=None, token=None, rid=1):
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if rid is not None:
            body["id"] = rid
        return self.client.post(reverse("mcp"), json.dumps(body), content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {token or self.pm_token}")

    def call(self, name, args, token=None):
        return self.rpc("tools/call", {"name": name, "arguments": args}, token).json()["result"]

    def test_needs_a_token(self):
        r = self.client.post(reverse("mcp"), "{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)
        self.assertIn("Bearer", r["WWW-Authenticate"])
        r = self.client.post(reverse("mcp"), "{}", content_type="application/json",
                             HTTP_AUTHORIZATION="Bearer orion_wrong")
        self.assertEqual(r.status_code, 401)

    def test_initialize_and_notifications(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}}).json()
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", r["result"]["capabilities"])
        self.assertEqual(self.rpc("notifications/initialized", rid=None).status_code, 202)

    def test_tools_follow_the_role(self):
        pm_tools = {t["name"] for t in self.rpc("tools/list").json()["result"]["tools"]}
        bo_tools = {t["name"] for t in self.rpc("tools/list", token=self.bo_token).json()["result"]["tools"]}
        self.assertIn("suggest_assignees", pm_tools)
        self.assertIn("suggest_dependencies", bo_tools)
        self.assertNotIn("suggest_assignees", bo_tools)
        r = self.rpc("tools/call", {"name": "suggest_assignees", "arguments": {"task_id": 1}},
                     token=self.bo_token).json()
        self.assertEqual(r["error"]["code"], -32602)

    def test_read_and_suggest(self):
        t = task(self.project, "Pricing page design")
        projects = self.call("list_projects", {})["structuredContent"]["projects"]
        self.assertEqual([p["name"] for p in projects], ["Website"])
        got = self.call("get_project", {"project_id": self.project.pk})["structuredContent"]
        self.assertEqual(got["tasks"][0]["title"], "Pricing page design")
        sugg = self.call("suggest_assignees", {"task_id": t.pk})["structuredContent"]
        self.assertEqual(sugg["candidates_best_first"][0]["username"], "ana")
        scope = self.call("check_project_scope", {"project_id": self.project.pk})["structuredContent"]
        self.assertIn(scope["verdict"], ("within", "tight", "out"))

    def test_changes_respect_the_rules(self):
        a = task(self.project, "A")
        b = task(self.project, "B", deps=[a])
        loop = self.call("add_dependency", {"task_id": a.pk, "depends_on_id": b.pk}, token=self.bo_token)
        self.assertTrue(loop["isError"])
        self.assertIn("Circular", loop["content"][0]["text"])
        ok = self.call("assign_task", {"task_id": a.pk, "username": "bo"})
        self.assertFalse(ok["isError"])
        a.refresh_from_db()
        self.assertEqual(a.assignee, self.bo)
        bad = self.call("assign_task", {"task_id": a.pk, "username": "acme"})
        self.assertTrue(bad["isError"])

    def test_create_task_and_outsider_project(self):
        res = self.call("create_task", {"project_id": self.project.pk, "title": "QA pass",
                                        "start_date": TODAY.isoformat(),
                                        "end_date": (TODAY + timedelta(days=2)).isoformat()})
        self.assertFalse(res["isError"])
        self.assertEqual(res["structuredContent"]["task"]["duration_days"], 3)
        secret = Project.objects.create(name="Not yours", start_date=TODAY)
        res = self.call("get_project", {"project_id": secret.pk})
        self.assertTrue(res["isError"])

    def test_batch(self):
        body = [{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "nope"}]
        r = self.client.post(reverse("mcp"), json.dumps(body), content_type="application/json",
                             HTTP_AUTHORIZATION=f"Bearer {self.pm_token}").json()
        self.assertEqual([x["id"] for x in r], [1, 2])
        self.assertEqual(r[1]["error"]["code"], -32601)

    def test_client_role_token_is_useless(self):
        row, raw = AISettingsService().create_token(self.bo, "x")
        Profile.objects.filter(user=self.bo).update(role=Role.CLIENT)
        self.assertEqual(self.rpc("ping", token=raw).status_code, 401)


class HealthTests(TestCase):
    def test_healthz(self):
        self.assertEqual(self.client.get("/healthz").json(), {"ok": True})
