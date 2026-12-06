"""The facts behind every AI suggestion. Pure Orion data, no AI model involved.

Like FishySchedule, where the AI only turns words into rules and the solver makes
the schedule, here Orion works out what's true and possible, and a model (the
user's own, or one connected over MCP) only ranks and explains it:

    team pace       task-days each person finishes per week (their last few weeks
                    of finished tasks; a default for people with little history),
                    scaled by their availability on the Employees page
    workload        open task-days each person has across every project
    scope check     will the remaining work in a project fit before its deadline
                    (or its planned end) at the team's current pace?
    new-project fit could the chosen people take on N more task-days by a date
                    without overcommitting?
    assignee fit    who suits a task: similar tasks they've finished, how much
                    open work they have, availability, department
    dependencies    "B probably needs A first", only pairs that are neither already
                    implied nor would create a loop

Numbers are task-days: a 3-day task is 3 task-days of work.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from accounts.models import Availability
from tasks.models import Task, TaskEvent, TaskEventKind, TaskStatus

AVAILABILITY_FACTOR = {Availability.AVAILABLE: 1.0, Availability.LIMITED: 0.5,
                       Availability.UNAVAILABLE: 0.0}
NOMINAL_PACE = 5.0       # task-days a week for a full-time person with no history yet
PACE_WINDOW_WEEKS = 6    # how far back "current pace" looks
MIN_HISTORY = 3          # finished tasks needed before their own pace is trusted
TIGHT_DAYS = 7           # finishing less than a week before the target counts as tight
FIT_BUFFER = 1.15        # a new project "fits" with 15% spare capacity


# ---------------------------------------------------------------- helpers
def today() -> date:
    return timezone.localdate()


def remaining_days(task: Task) -> float:
    """Task-days still to do: all of a task not started, half of one in progress."""
    if task.status == TaskStatus.COMPLETE:
        return 0.0
    if task.status == TaskStatus.IN_PROGRESS:
        return task.duration_days * 0.5
    return float(task.duration_days)


def availability_of(user) -> str:
    try:
        return user.profile.availability
    except Exception:  # no Profile row: an available team member
        return Availability.AVAILABLE


def department_of(user) -> str:
    try:
        return user.profile.department
    except Exception:
        return ""


_STOP = set("""a an and the of for to in on with by at from into via vs per or our your my
this that these those new add update fix make set up do it its be is are was task tasks
page pages part phase step v1 v2 first second final""".split())
_WORD = re.compile(r"[a-z][a-z0-9+#]{2,}")


def words(text: str) -> set[str]:
    out = set()
    for w in _WORD.findall((text or "").lower()):
        if w in _STOP:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]  # "reports" ~ "report"
        out.add(w)
    return out


# ---------------------------------------------------------------- pace + workload
@dataclass
class MemberLoad:
    user: object
    availability: str
    department: str
    pace: float                  # task-days per week, availability included
    pace_source: str             # "history" or "default"
    finished_recently: int       # tasks finished in the pace window
    open_days: float             # open task-days across all projects
    open_days_here: float = 0.0  # ...in the project being looked at
    projects_active: int = 0

    @property
    def username(self) -> str:
        return self.user.get_username()

    @property
    def weeks_of_work(self) -> float | None:
        return None if self.pace <= 0 else self.open_days / self.pace

    def as_dict(self) -> dict:
        w = self.weeks_of_work
        return {"user_id": self.user.pk, "username": self.username,
                "availability": self.availability, "department": self.department,
                "pace_task_days_per_week": round(self.pace, 1), "pace_source": self.pace_source,
                "finished_last_weeks": self.finished_recently,
                "open_task_days_all_projects": round(self.open_days, 1),
                "open_task_days_this_project": round(self.open_days_here, 1),
                "weeks_of_open_work": None if w is None else round(w, 1)}


def member_loads(users, project_id: int | None = None) -> list[MemberLoad]:
    users = list(users)
    ids = [u.pk for u in users]
    since = timezone.now() - timedelta(weeks=PACE_WINDOW_WEEKS)

    finished = defaultdict(dict)  # user -> {task id: duration}
    for ev in (TaskEvent.objects.filter(kind=TaskEventKind.DONE, created_at__gte=since,
                                        task__assignee_id__in=ids)
               .select_related("task")):
        if ev.task.status == TaskStatus.COMPLETE:  # reopened since: doesn't count
            finished[ev.task.assignee_id][ev.task_id] = ev.task.duration_days

    open_all, open_here, active = defaultdict(float), defaultdict(float), defaultdict(set)
    for t in Task.objects.filter(assignee_id__in=ids).exclude(status=TaskStatus.COMPLETE):
        r = remaining_days(t)
        open_all[t.assignee_id] += r
        active[t.assignee_id].add(t.project_id)
        if t.project_id == project_id:
            open_here[t.assignee_id] += r

    out = []
    for u in users:
        done = finished.get(u.pk, {})
        factor = AVAILABILITY_FACTOR.get(availability_of(u), 1.0)
        if len(done) >= MIN_HISTORY:
            base, source = sum(done.values()) / PACE_WINDOW_WEEKS, "history"
        else:
            base, source = NOMINAL_PACE, "default"
        out.append(MemberLoad(user=u, availability=availability_of(u), department=department_of(u),
                              pace=base * factor, pace_source=source, finished_recently=len(done),
                              open_days=open_all[u.pk], open_days_here=open_here[u.pk],
                              projects_active=len(active[u.pk])))
    return out


# ---------------------------------------------------------------- scope check
@dataclass
class ScopeReport:
    project: object
    target_end: date | None
    target_source: str            # "deadline", "plan" or "none"
    plan_end: date | None         # the scheduling engine's end date (dependencies only)
    remaining: float
    unassigned: float
    weekly_capacity: float        # task-days a week the team can put into this project
    projected_end: date | None    # when the work is done at the current pace
    verdict: str                  # "done", "within", "tight", "out", "no_capacity"
    days_to_spare: int | None     # target - projected (negative = late)
    members: list[MemberLoad] = field(default_factory=list)
    bottlenecks: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    VERDICT_LABELS = {"done": "Done", "within": "Within scope", "tight": "Tight",
                      "out": "Out of scope", "no_capacity": "No capacity"}

    @property
    def verdict_label(self) -> str:
        return self.VERDICT_LABELS[self.verdict]

    def as_dict(self) -> dict:
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        return {"project_id": self.project.pk, "project": self.project.name,
                "verdict": self.verdict, "verdict_label": self.verdict_label,
                "target_end": iso(self.target_end), "target_source": self.target_source,
                "plan_end": iso(self.plan_end), "projected_end": iso(self.projected_end),
                "days_to_spare": self.days_to_spare,
                "remaining_task_days": round(self.remaining, 1),
                "unassigned_task_days": round(self.unassigned, 1),
                "team_task_days_per_week_on_this_project": round(self.weekly_capacity, 1),
                "members": [m.as_dict() for m in self.members],
                "bottlenecks": self.bottlenecks, "notes": self.notes}


def _share(m: MemberLoad) -> float:
    """How much of a person's week goes to this project: their share of their open
    work, or an even split across their projects when they have none here yet."""
    if m.open_days > 0:
        return m.open_days_here / m.open_days if m.open_days_here else 0.0
    return 1.0 / max(1, m.projects_active or 1)


def scope_check(project, members, tasks: list[Task], ratio: dict[int, float] | None = None) -> ScopeReport:
    """`ratio` (user id -> factor, from signals.ratios) scales each person's remaining work
    by how long their tasks really take compared with the estimate."""
    ratio = ratio or {}
    loads = member_loads(members, project.pk)
    for m in loads:
        f = ratio.get(m.user.pk, 1.0)
        m.open_days_here *= f
        m.open_days *= f
    start = max(today(), project.start_date)
    remaining = sum(remaining_days(t) * ratio.get(t.assignee_id, 1.0) for t in tasks)
    unassigned = sum(remaining_days(t) for t in tasks if t.assignee_id is None)
    plan_end = max((t.scheduled_end for t in tasks if t.scheduled_end), default=None)
    deadline = getattr(project, "deadline", None)
    target, source = (deadline, "deadline") if deadline else (plan_end, "plan" if plan_end else "none")

    # Unassigned work goes to whoever has time; assigned work to its assignee.
    weekly = 0.0
    for m in loads:
        if m.pace <= 0:
            continue
        share = _share(m)
        if unassigned and share == 0:
            share = 1.0 / max(1, m.projects_active + 1)  # free hands can pick up unassigned work
        weekly += m.pace * share

    notes, bottlenecks = [], []
    if remaining == 0:
        verdict, projected, spare = "done", None, None
    elif weekly <= 0:
        verdict, projected, spare = "no_capacity", None, None
        notes.append("Nobody on the project is available, so the remaining work can't be done.")
    else:
        projected = start + timedelta(days=math.ceil(remaining / weekly * 7) - 1)
        if plan_end and plan_end > projected:
            projected = plan_end  # dependencies can't be beaten by adding hands
            notes.append("Dependencies set the finish date, not the team's pace.")
        spare = (target - projected).days if target else None
        if spare is None:
            verdict = "within"
            notes.append("No deadline is set, so this only shows when the work should be done.")
        elif spare < 0:
            verdict = "out"
        elif spare < TIGHT_DAYS:
            verdict = "tight"
        else:
            verdict = "within"

        # Whose own queue on this project runs past the target?
        for m in loads:
            if m.open_days_here <= 0:
                continue
            per_week = m.pace * max(_share(m), 0.0)
            if per_week <= 0:
                bottlenecks.append({"username": m.username, "open_task_days": round(m.open_days_here, 1),
                                    "finishes": None, "why": f"{m.availability} but has work assigned"})
                continue
            finish = start + timedelta(days=math.ceil(m.open_days_here / per_week * 7) - 1)
            if target and finish > target:
                bottlenecks.append({"username": m.username, "open_task_days": round(m.open_days_here, 1),
                                    "finishes": finish.isoformat(),
                                    "why": f"their work here takes until {finish:%b %d}"})
        # Latest finishers first; the top three are where moving work helps most.
        bottlenecks.sort(key=lambda b: b["finishes"] or "9999", reverse=True)
        bottlenecks = bottlenecks[:3]
        if unassigned:
            notes.append(f"{unassigned:g} task-days are unassigned.")
    adjusted = [f"{m.username} {'+' if ratio[m.user.pk] > 1 else ''}{round((ratio[m.user.pk] - 1) * 100)}%"
                for m in loads if abs(ratio.get(m.user.pk, 1.0) - 1) >= 0.1]
    if adjusted:
        notes.append("Work left is adjusted for how long tasks really take compared with their "
                     "estimates: " + ", ".join(adjusted) + ".")
    new_people = [m.username for m in loads if m.pace_source == "default" and m.pace > 0]
    if new_people:
        notes.append(f"Default pace ({NOMINAL_PACE:g} task-days a week) used for {', '.join(new_people)}: "
                     f"under {MIN_HISTORY} finished tasks in the last {PACE_WINDOW_WEEKS} weeks.")
    return ScopeReport(project=project, target_end=target, target_source=source, plan_end=plan_end,
                       remaining=remaining, unassigned=unassigned, weekly_capacity=weekly,
                       projected_end=projected, verdict=verdict, days_to_spare=spare,
                       members=loads, bottlenecks=bottlenecks, notes=notes)


# ---------------------------------------------------------------- new project fit
@dataclass
class FitReport:
    work_days: float
    start: date
    deadline: date
    free_days: float
    verdict: str                  # "fits", "tight", "overcommits"
    members: list[dict]

    LABELS = {"fits": "Fits", "tight": "Tight", "overcommits": "Overcommits the team"}

    @property
    def verdict_label(self) -> str:
        return self.LABELS[self.verdict]

    @property
    def shortfall(self) -> float:
        return max(0.0, self.work_days - self.free_days)

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "verdict_label": self.verdict_label,
                "work_task_days": self.work_days, "free_task_days": round(self.free_days, 1),
                "shortfall_task_days": round(self.shortfall, 1),
                "start": self.start.isoformat(), "deadline": self.deadline.isoformat(),
                "members": self.members}


def new_project_fit(users, work_days: float, start: date, deadline: date) -> FitReport:
    """Could these people do `work_days` more between start and deadline, after
    the open work they already have (which they're assumed to finish first)?"""
    loads = member_loads(users)
    now = today()
    window_weeks = max(0, (deadline - max(start, now)).days + 1) / 7
    to_deadline_weeks = max(0, (deadline - now).days + 1) / 7
    rows, free = [], 0.0
    for m in loads:
        f = min(m.pace * window_weeks, max(0.0, m.pace * to_deadline_weeks - m.open_days))
        free += f
        rows.append({**m.as_dict(), "free_task_days_by_deadline": round(f, 1)})
    if free >= work_days * FIT_BUFFER:
        verdict = "fits"
    elif free >= work_days:
        verdict = "tight"
    else:
        verdict = "overcommits"
    rows.sort(key=lambda r: -r["free_task_days_by_deadline"])
    return FitReport(work_days=work_days, start=start, deadline=deadline, free_days=free,
                     verdict=verdict, members=rows)


# ---------------------------------------------------------------- assignee fit
# The kind of work each common department does, so "Build store locator" fits Engineering.
DEPARTMENT_WORK = {
    "engineering": {"build", "implement", "api", "integrate", "backend", "frontend", "code", "develop",
                    "bug", "fix", "deploy", "database", "migrate", "screen", "app"},
    "development": {"build", "implement", "api", "integrate", "backend", "frontend", "code", "develop"},
    "design": {"design", "wireframe", "mockup", "prototype", "visual", "logo", "brand", "ux", "ui"},
    "content": {"write", "copy", "edit", "content", "article", "blog", "proofread", "newsletter"},
    "qa": {"test", "testing", "qa", "regression", "audit", "verify", "accessibility"},
    "marketing": {"campaign", "social", "email", "seo", "launch", "ad"},
}

@dataclass
class Candidate:
    load: MemberLoad
    score: int
    similar: list[str]
    reasons: list[str]
    excluded: bool = False
    ai_reason: str = ""

    @property
    def user(self):
        return self.load.user

    def as_dict(self) -> dict:
        return {**self.load.as_dict(), "score": self.score, "similar_finished_tasks": self.similar,
                "reasons": self.reasons, "excluded": self.excluded,
                **({"ai_reason": self.ai_reason} if self.ai_reason else {})}


def assignee_candidates(task: Task, members) -> list[Candidate]:
    """Every assignable member, best fit first (excluded ones last)."""
    loads = member_loads(members, task.project_id)
    want = words(f"{task.title} {task.description}")
    done = defaultdict(list)
    for t in (Task.objects.filter(assignee__in=[m.user for m in loads], status=TaskStatus.COMPLETE)
              .exclude(pk=task.pk).only("title", "description", "assignee_id")):
        overlap = want & words(f"{t.title} {t.description}")
        if overlap:
            done[t.assignee_id].append((len(overlap), t.title))

    out = []
    for m in loads:
        matches = sorted(done.get(m.user.pk, []), reverse=True)
        skill = min(1.0, sum(min(n, 3) for n, _ in matches) / 6)
        dept_words = words(m.department) | DEPARTMENT_WORK.get(m.department.strip().lower(), set())
        dept = bool(m.department) and bool(dept_words & want)
        if dept:
            skill = min(1.0, skill + 0.3)
        own = remaining_days(task) if task.assignee_id == m.user.pk else 0.0
        weeks = None if m.pace <= 0 else max(0.0, m.open_days - own) / m.pace
        free = 0.0 if weeks is None else 1 / (1 + weeks)
        avail = AVAILABILITY_FACTOR.get(m.availability, 1.0)
        reasons = []
        if matches:
            reasons.append(f"finished {len(matches)} similar task{'s' if len(matches) != 1 else ''}")
        if dept:
            reasons.append(f"in {m.department}")
        if weeks is not None:
            reasons.append("no other open work" if weeks == 0 else f"{weeks:.1f} weeks of other open work")
        if m.availability != Availability.AVAILABLE:
            reasons.append(dict(Availability.choices)[m.availability].lower())
        excluded = avail == 0
        score = 0 if excluded else round(100 * (0.45 * skill + 0.40 * free + 0.15 * avail))
        out.append(Candidate(load=m, score=score, similar=[t for _, t in matches[:3]],
                             reasons=reasons, excluded=excluded))
    out.sort(key=lambda c: (c.excluded, -c.score, c.load.username))
    return out


# ---------------------------------------------------------------- dependencies
PHASES = [  # earlier phases come first
    {"research", "requirement", "spec", "plan", "planning", "design", "wireframe", "mockup",
     "prototype", "schema", "outline", "scope", "brief", "discovery", "sketch"},
    {"build", "implement", "develop", "code", "write", "create", "setup", "integrate", "draft",
     "configure", "backend", "frontend", "migrate", "content", "copy", "produce", "shoot"},
    {"test", "testing", "qa", "review", "verify", "validate", "audit", "proofread", "check",
     "feedback", "approval", "approve", "polish", "revise", "edit"},
    {"deploy", "launch", "release", "publish", "ship", "deliver", "handoff", "present",
     "demo", "go-live", "golive", "announce", "rollout", "print", "send"},
]


def phase_of(ws: set[str]) -> int | None:
    found = [i for i, p in enumerate(PHASES) if ws & p]
    return max(found) if found else None


def subject(ws: set[str]) -> set[str]:
    return ws - set().union(*PHASES)


class DepGraph:
    """task -> what it depends on, with reachability for cycle/redundancy checks."""

    def __init__(self, tasks: list[Task]):
        self.deps = {t.pk: {d.pk for d in t.depends_on.all()} for t in tasks}

    def needs(self, a: int, b: int) -> bool:
        """Does a (transitively) depend on b?"""
        seen, stack = set(), [a]
        while stack:
            n = stack.pop()
            for d in self.deps.get(n, ()):
                if d == b:
                    return True
                if d not in seen:
                    seen.add(d)
                    stack.append(d)
        return False

    def check(self, task_id: int, dep_id: int) -> str | None:
        """Why 'task depends on dep' can't be added, or None if it can."""
        if task_id == dep_id:
            return "a task can't depend on itself"
        if task_id not in self.deps or dep_id not in self.deps:
            return "both tasks must be in this project"
        if self.needs(dep_id, task_id):
            return "it would create a loop"
        if self.needs(task_id, dep_id):
            return "it's already implied"
        return None

    def add(self, task_id: int, dep_id: int) -> None:
        self.deps[task_id].add(dep_id)


@dataclass
class DepSuggestion:
    task: Task
    depends_on: Task
    reason: str
    source: str = "pattern"   # "pattern" (Orion's rules) or "ai"
    confidence: float = 0.5

    def as_dict(self) -> dict:
        return {"task_id": self.task.pk, "task": self.task.title,
                "depends_on_id": self.depends_on.pk, "depends_on": self.depends_on.title,
                "reason": self.reason, "source": self.source}


def dependency_candidates(tasks: list[Task], limit: int = 12) -> list[DepSuggestion]:
    graph = DepGraph(tasks)
    info = {t.pk: (words(f"{t.title} {t.description}"), t) for t in tasks}
    found = []
    for b_id, (bw, b) in info.items():
        for a_id, (aw, a) in info.items():
            if a_id == b_id or b.status == TaskStatus.COMPLETE:
                continue
            pa, pb = phase_of(aw), phase_of(bw)
            shared = subject(aw) & subject(bw)
            reason, conf = None, 0.0
            if pa is not None and pb is not None and pb > pa and shared:
                reason = (f"“{b.title}” looks like a later step ({_PHASE_NAMES[pb]}) of the same "
                          f"work as “{a.title}” ({_PHASE_NAMES[pa]}): {', '.join(sorted(shared)[:3])}")
                conf = 0.6 + 0.1 * min(3, len(shared)) - 0.15 * (pb - pa - 1)  # next phase first
            elif (len(shared) >= 2 and a.planned_end and b.planned_start
                  and b.planned_start > a.planned_end):
                reason = (f"“{b.title}” is planned to start after “{a.title}” ends and covers the "
                          f"same thing ({', '.join(sorted(shared)[:3])})")
                conf = 0.4 + 0.05 * min(4, len(shared))
            if reason:
                found.append(DepSuggestion(task=b, depends_on=a, reason=reason, confidence=conf))
    found.sort(key=lambda s: -s.confidence)
    out = []
    for s in found:
        if graph.check(s.task.pk, s.depends_on.pk) is None:
            graph.add(s.task.pk, s.depends_on.pk)
            out.append(s)
        if len(out) >= limit:
            break
    # Drop any pick that the other picks already imply (A->B, B->C makes A->C redundant).
    kept = []
    for s in out:
        graph.deps[s.task.pk].discard(s.depends_on.pk)
        if graph.needs(s.task.pk, s.depends_on.pk):
            continue
        graph.add(s.task.pk, s.depends_on.pk)
        kept.append(s)
    return kept


_PHASE_NAMES = ["planning", "building", "checking", "shipping"]


def all_staff():
    """Everyone who can be given work (used by the new-project fit check)."""
    from accounts.services import RoleService
    roles = RoleService()
    users = get_user_model().objects.filter(is_active=True).select_related("profile").order_by("username")
    return [u for u in users if roles.can(u, "update_status")]
