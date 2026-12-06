"""python manage.py seed_demo_agency [--reset]

A whole demo agency, "Harbor & Pine Studio", that exercises every Orion feature:
roles, employees, clients, schedules, standups, Gantt charts, client dashboards,
and all the AI insights (they need weeks of history to say anything useful, so
this writes six weeks of it).

    Mobile App Launch (demo)        sprint in flight (the standup demo), client Acme
    Bluefin Coffee website (demo)   healthy, but tasks missing obvious dependencies
    Northwind patient portal (demo) overloaded: out of scope, blocked, someone on leave
    Acme spring campaign (demo)     signed, empty: for "Plan from a brief"
    Harbor internal tools (demo)    finished work from the last 6 weeks (pace + estimates)

Every user's password is "orion-demo". Everything is labelled "(demo)"; --reset
deletes those projects and builds them again. It never touches other projects.
Live projects go through TaskService (so the engine schedules them and the
activity log is written the normal way); only the timestamps are moved back.
"""
from __future__ import annotations

import random
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from accounts.models import Availability, Profile, Role
from ai.services import AISettingsService
from notifications.publisher import InMemoryPublisher
from projects.access import ProjectAccess
from projects.models import ClientNote, ClientUpdate, Project
from scheduling import Scheduler
from tasks.models import GanttReport, Task, TaskEvent, TaskEventKind, TaskKind, TaskStatus
from tasks.repository import TaskRepository
from tasks.services import NewTask, TaskService

PASSWORD = "orion-demo"
MOBILE = "Mobile App Launch (demo)"
BLUEFIN = "Bluefin Coffee website (demo)"
NORTHWIND = "Northwind patient portal (demo)"
SPRING = "Acme spring campaign (demo)"
INTERNAL = "Harbor internal tools (demo)"
PROJECTS = [MOBILE, BLUEFIN, NORTHWIND, SPRING, INTERNAL]

# username, role, first, last, department, availability
PEOPLE = [
    ("maya", Role.ADMIN, "Maya", "Okafor", "Operations", Availability.AVAILABLE),
    ("sam", Role.PROJECT_MANAGER, "Sam", "Reyes", "Delivery", Availability.AVAILABLE),
    ("priya", Role.PROJECT_MANAGER, "Priya", "Natarajan", "Delivery", Availability.AVAILABLE),
    ("alice", Role.TEAM_MEMBER, "Alice", "Chen", "Engineering", Availability.AVAILABLE),
    ("bob", Role.TEAM_MEMBER, "Bob", "Martin", "Engineering", Availability.AVAILABLE),
    ("carol", Role.TEAM_MEMBER, "Carol", "Diaz", "Design", Availability.AVAILABLE),
    ("dan", Role.TEAM_MEMBER, "Dan", "Kowalski", "Engineering", Availability.LIMITED),
    ("elena", Role.TEAM_MEMBER, "Elena", "Rossi", "Design", Availability.AVAILABLE),
    ("felix", Role.TEAM_MEMBER, "Felix", "Grant", "Content", Availability.AVAILABLE),
    ("gus", Role.TEAM_MEMBER, "Gus", "Lindqvist", "QA", Availability.UNAVAILABLE),
    ("hana", Role.TEAM_MEMBER, "Hana", "Sato", "Engineering", Availability.AVAILABLE),
    ("acme", Role.CLIENT, "Acme", "Outdoor Co.", "", Availability.AVAILABLE),
    ("bluefin", Role.CLIENT, "Bluefin", "Coffee", "", Availability.AVAILABLE),
    ("northwind", Role.CLIENT, "Northwind", "Clinic", "", Availability.AVAILABLE),
]

# Six weeks of finished work per person: how fast they really are compared with their
# estimates (bias), how many gap days between tasks, and what kind of work they do.
HISTORY = {
    "alice": (1.0, 1, "eng"), "bob": (1.2, 1, "eng"), "carol": (1.5, 0, "design"),
    "dan": (1.15, 1, "eng"), "elena": (1.1, 1, "design"), "felix": (0.8, 1, "content"),
    "gus": (1.0, 1, "qa"),
}
TITLES = {
    "eng": ["Build {} API", "Implement {} screen", "Integrate {} service", "Fix {} performance"],
    "design": ["Design {} page", "Wireframe {} flow", "Design {} components"],
    "content": ["Write {} copy", "Edit {} content", "Write {} help article"],
    "qa": ["Test {} flow", "Regression test {}"],
}
SUBJECTS = ["reports", "search", "profile", "dashboard", "onboarding", "settings", "booking",
            "newsletter", "invoices", "menu", "checkout", "timesheet", "login", "messaging"]

SPRING_BRIEF = """Acme spring campaign: brief from the client call
- Campaign strategy and messaging (3 days)
- Design landing page (4 days)
- Write landing page copy 3d
- Build landing page 5d
- Design email templates 2d
- Build email templates 2d
- Test landing page and emails 2d
- Launch campaign"""


class Command(BaseCommand):
    help = "Create the Harbor & Pine Studio demo agency, with six weeks of history."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete the demo projects first.")

    def handle(self, *args, reset=False, **options):
        existing = Project.objects.filter(name__in=PROJECTS)
        if existing.exists() and not reset:
            self.stdout.write("The demo agency already exists. Use --reset to rebuild it.")
            return
        self.rng = random.Random(450)
        self.now = timezone.localtime()
        self.today = self.now.date()
        with transaction.atomic():
            existing.delete()
            self.svc = TaskService(TaskRepository(), Scheduler(), ProjectAccess(), InMemoryPublisher())
            self.p = self._people()
            self._history()
            mobile = self._mobile()
            bluefin = self._bluefin()
            northwind = self._northwind()
            spring = self._spring()
            _, token = AISettingsService().create_token(self.p["sam"], "Demo MCP token")
        self._report(mobile, bluefin, northwind, spring, token)

    # ---- helpers ----------------------------------------------------------
    def at(self, days_ago: int, hour: int = 10, minute: int = 0) -> datetime:
        day = self.today - timedelta(days=days_ago)
        return timezone.make_aware(datetime.combine(day, time(hour, minute)))

    def did(self, when, fn, *args, **kwargs):
        """Run a TaskService call, then date what it wrote at `when`."""
        before = set(TaskEvent.objects.values_list("pk", flat=True))
        result = fn(*args, **kwargs)
        new = TaskEvent.objects.exclude(pk__in=before)
        for task_id, kind in new.values_list("task_id", "kind"):
            if kind == TaskEventKind.CREATED:
                Task.objects.filter(pk=task_id).update(created_at=when)
            if kind == TaskEventKind.BLOCKED:
                Task.objects.filter(pk=task_id, blocked_since__isnull=False).update(blocked_since=when)
        new.update(created_at=when)
        return result

    def project(self, name, start, members, owner=None, deadline=None):
        project = Project.objects.create(name=name, start_date=start, deadline=deadline,
                                         owner=self.p[owner] if owner else None)
        project.members.add(*[self.p[m] for m in members])
        return project

    def add(self, project, who, title, first_day, days, assignee=None, deps=(), kind=TaskKind.TASK,
            when=None, description=""):
        """A task planned to start `first_day` days after the project starts."""
        new = NewTask(title, start_date=project.start_date + timedelta(days=first_day),
                      end_date=project.start_date + timedelta(days=first_day + days - 1),
                      description=description, assignee_id=self.p[assignee].pk if assignee else None,
                      depends_on_ids=[t.pk for t in deps], kind=kind)
        return self.did(when or self.at((self.today - project.start_date).days, 9), self.svc.add_task,
                        self.p[who], project.pk, new)

    def status(self, days_ago, who, task, value, hour=10):
        self.did(self.at(days_ago, hour), self.svc.update_status, self.p[who], task.pk, value)

    def worked(self, who, task, started_days_ago, took_days, done=True):
        """In progress from `started_days_ago`; complete `took_days` later (inclusive)."""
        self.status(started_days_ago, who, task, TaskStatus.IN_PROGRESS, 9)
        if done:
            self.status(started_days_ago - took_days + 1, who, task, TaskStatus.COMPLETE, 16)

    def block(self, days_ago, who, task, reason):
        self.did(self.at(days_ago, 14), self.svc.set_blocked, self.p[who], task.pk, reason)

    # ---- people -------------------------------------------------------------
    def _people(self):
        User = get_user_model()
        people = {}
        for username, role, first, last, dept, avail in PEOPLE:
            user, _ = User.objects.get_or_create(username=username)
            user.first_name, user.last_name = first, last
            user.email = f"{username}@{'harborpine.example' if role != Role.CLIENT else username + '.example'}"
            user.set_password(PASSWORD)
            user.save()
            Profile.objects.update_or_create(user=user, defaults={
                "role": role, "department": dept, "availability": avail})
            people[username] = user
        return people

    # ---- six weeks of finished work (pace + estimate accuracy) -----------------
    def _history(self):
        start = self.today - timedelta(days=50)
        project = self.project(INTERNAL, start, [u for u, *_ in PEOPLE if u not in ("acme", "bluefin", "northwind")])
        events = []
        for who, (bias, gap, kind) in HISTORY.items():
            cursor = self.today - timedelta(days=44)
            subjects = self.rng.sample(SUBJECTS, len(SUBJECTS))
            i = 0
            while True:
                planned = self.rng.choice([2, 3, 3, 4, 5])
                took = max(1, round(planned * bias))
                end = cursor + timedelta(days=took - 1)
                if end >= self.today - timedelta(days=2):
                    break
                title = self.rng.choice(TITLES[kind]).format(subjects[i % len(subjects)])
                i += 1
                t = Task.objects.create(project=project, title=title, duration_days=planned,
                                        assignee=self.p[who], created_by=self.p["maya"],
                                        status=TaskStatus.COMPLETE, planned_start=cursor,
                                        scheduled_start=cursor, scheduled_end=cursor + timedelta(days=planned - 1),
                                        slack_days=0, kind=TaskKind.TASK)
                began = timezone.make_aware(datetime.combine(cursor, time(9)))
                finished = timezone.make_aware(datetime.combine(end, time(16)))
                Task.objects.filter(pk=t.pk).update(created_at=began - timedelta(days=2))
                events += [TaskEvent(project=project, task=t, actor=self.p["maya"], kind=TaskEventKind.CREATED,
                                     new_value="task", created_at=began - timedelta(days=2)),
                           TaskEvent(project=project, task=t, actor=self.p[who], kind=TaskEventKind.IN_PROGRESS,
                                     old_value="todo", new_value="in_progress", created_at=began),
                           TaskEvent(project=project, task=t, actor=self.p[who], kind=TaskEventKind.DONE,
                                     old_value="in_progress", new_value="complete", created_at=finished)]
                cursor = end + timedelta(days=1 + gap)
        # Hana just joined: one finished task, so Orion uses a default pace for her.
        t = Task.objects.create(project=project, title="Set up local dev environment", duration_days=2,
                                assignee=self.p["hana"], status=TaskStatus.COMPLETE,
                                planned_start=self.today - timedelta(days=8), kind=TaskKind.TASK)
        events += [TaskEvent(project=project, task=t, actor=self.p["hana"], kind=TaskEventKind.IN_PROGRESS,
                             created_at=self.at(8, 9)),
                   TaskEvent(project=project, task=t, actor=self.p["hana"], kind=TaskEventKind.DONE,
                             created_at=self.at(6, 16))]
        TaskEvent.objects.bulk_create(events)

    # ---- Mobile App Launch: the standup demo, plus a client and a deadline -----------
    def _mobile(self):
        call_command("seed_standup_demo", reset=True, stdout=_Quiet())
        project = Project.objects.get(name=MOBILE)
        project.owner = self.p["acme"]
        project.deadline = self.today + timedelta(days=5)
        project.save()
        ClientNote.objects.create(project=project, author=self.p["acme"],
                                  text="Could the beta include Apple Pay? Our customers keep asking for it.")
        report = GanttReport.objects.create(project=project, reporter=self.p["acme"],
                                            message=f"Beta release looks like it is a week later than we agreed "
                                                    f"({(self.today - timedelta(days=2)):%b} {(self.today - timedelta(days=2)).day})")
        GanttReport.objects.filter(pk=report.pk).update(created_at=self.at(0, 8))
        u = ClientUpdate.objects.create(project=project, author=self.p["sam"], text=(
            "Hi Acme team, quick update: research, wireframes, the visual design and the login API are done. "
            "We're now building the payment flow and the app's main screens. One thing to flag: we're waiting "
            "on Stripe production keys from your finance team, which the checkout depends on. We'll confirm "
            "the beta date once those arrive."))
        ClientUpdate.objects.filter(pk=u.pk).update(created_at=self.at(4, 15))
        return project

    # ---- Bluefin: healthy, but some obvious dependencies are missing ----------------
    def _bluefin(self):
        start = self.today - timedelta(days=21)
        pr = self.project(BLUEFIN, start, ["priya", "carol", "elena", "felix", "bob", "hana"],
                          owner="bluefin", deadline=self.today + timedelta(days=40))
        a = lambda *args, **kw: self.add(pr, "priya", *args, **kw)  # noqa: E731
        discovery = a("Discovery workshop with Bluefin", 0, 2, "priya")
        sitemap = a("Sitemap and content plan", 2, 3, "felix", [discovery])
        design_home = a("Design homepage", 5, 3, "carol", [sitemap])
        build_home = a("Build homepage", 8, 5, "bob", [design_home])
        # Menu and ordering: tasks added one by one, without dependencies (Orion spots them)
        design_menu = a("Design menu page", 18, 4, "elena", description="Seasonal drinks get their own section")
        menu_copy = a("Write menu copy", 18, 3, "felix")
        a("Build menu page", 22, 4, "hana")
        a("Test menu page", 27, 2)
        design_order = a("Design online ordering flow", 21, 4, "carol")
        a("Build online ordering flow", 25, 6, "bob", [design_order])
        a("Test online ordering flow", 32, 3)
        a("Build store locator", 26, 3)
        a("Design loyalty card page", 28, 2)
        a("Launch website", 38, 1, "priya", [build_home])

        self.worked("priya", discovery, 21, 2)
        self.worked("felix", sitemap, 19, 3)
        self.worked("carol", design_home, 16, 4)        # ran a day over, like her history
        self.worked("bob", build_home, 13, 6)
        self.worked("felix", menu_copy, 3, 2)           # faster than estimated, like his history
        self.worked("elena", design_menu, 3, 0, done=False)
        self.worked("carol", design_order, 0, 0, done=False)
        ClientNote.objects.create(project=pr, author=self.p["bluefin"],
                                  text="Can the menu show seasonal drinks separately from the core menu?")
        return pr

    # ---- Northwind: too much work for the time left ----------------------------
    def _northwind(self):
        start = self.today - timedelta(days=28)
        pr = self.project(NORTHWIND, start, ["sam", "alice", "dan", "gus", "hana"],
                          owner="northwind", deadline=self.today + timedelta(days=21))
        a = lambda *args, **kw: self.add(pr, "sam", *args, **kw)  # noqa: E731
        reqs = a("Requirements with clinic staff", 0, 4, "sam")
        model = a("Patient data model", 4, 3, "alice", [reqs])
        booking_api = a("Build appointment booking API", 8, 10, "dan", [model])
        ehr = a("Integrate with EHR system", 10, 8, "alice", [model])
        booking_ui = a("Build appointment booking screens", 18, 6, "hana", [booking_api])
        labs = a("Build lab results view", 18, 8, "alice", [ehr])
        messaging = a("Build secure patient messaging", 20, 10, "hana", [model])
        onboarding = a("Patient onboarding screens", 24, 6, "dan", [booking_ui])
        hipaa = a("Security review (HIPAA)", 30, 5, None, [labs, messaging])
        audit = a("Accessibility audit", 34, 5, "gus", [onboarding])
        test_booking = a("Test booking flow", 30, 4, "gus", [booking_ui])
        a("Launch patient portal", 40, 1, "sam", [hipaa, audit, test_booking])

        self.worked("sam", reqs, 28, 4)
        self.worked("alice", model, 23, 4)
        self.worked("dan", booking_api, 19, 0, done=False)    # 10-day task, still going: overdue
        self.worked("alice", ehr, 17, 0, done=False)
        self.block(6, "alice", ehr, "Waiting on Northwind IT for EHR sandbox credentials")
        bug = a("Bug: booking times show in UTC", 20, 1, "hana", kind=TaskKind.BUG, when=self.at(3, 11))
        self.worked("hana", bug, 2, 0, done=False)
        r = GanttReport.objects.create(project=pr, reporter=self.p["northwind"],
                                       message="The chart shows the patient portal launching weeks after the "
                                               "date we agreed. Is the launch really that late?")
        GanttReport.objects.filter(pk=r.pk).update(created_at=self.at(1, 11))
        r = GanttReport.objects.create(project=pr, reporter=self.p["alice"],
                                       message="Lab results view starts way too late on the chart")
        GanttReport.objects.filter(pk=r.pk).update(created_at=self.at(1, 15))
        return pr

    # ---- Acme spring campaign: signed, nothing planned yet --------------------------
    def _spring(self):
        return self.project(SPRING, self.today + timedelta(days=7), ["priya", "carol", "elena", "felix", "bob"],
                            owner="acme", deadline=self.today + timedelta(days=49))

    # ---- what to do next -------------------------------------------------------
    def _report(self, mobile, bluefin, northwind, spring, token):
        w = self.stdout.write
        w(self.style.SUCCESS("Harbor & Pine Studio demo agency is ready."))
        w(f"Every user's password: {PASSWORD}")
        w("  Admin: maya   Project managers: sam, priya")
        w("  Team: alice, bob, carol, dan (limited), elena, felix, gus (on leave), hana (new)")
        w("  Clients: acme, bluefin, northwind")
        w("Projects:")
        for p in (mobile, bluefin, northwind, spring):
            w(f"  /projects/{p.pk}/  {p.name}")
        w("Demo MCP token for sam (shown once; Settings > MCP access can make more):")
        w(f"  {token}")
        w("Brief to paste on the spring campaign's Plan from a brief page:")
        w(SPRING_BRIEF)


class _Quiet:
    def write(self, *a, **k):
        pass

    def flush(self):
        pass
