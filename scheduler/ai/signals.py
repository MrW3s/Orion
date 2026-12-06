"""Facts for Orion 5.1's assistant features. Pure Orion data, no AI model.

    estimate_accuracy   how long each person's tasks really take vs. their estimate
    slip_warnings       tasks that are late, blocked or starting late, how far each
                        will push its dependents and the project end, who could help
    progress_facts      a project's progress in client-safe terms (no names, no
                        internal reasons), for the client update draft
    triage_reports      for each open "the chart looks wrong" report, the task(s)
                        most likely behind it, and why
    parse_task_text     "Bo builds the pricing page after design, 3 days" -> Add task
                        form fields, without an AI model
    parse_brief_lines   a pasted brief -> draft tasks, one per line, without an AI model
    lay_out_plan        dates for a draft plan, each task after the ones it waits for

Durations follow Orion's convention: both ends count, so Mon to Wed is 3 days.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.utils import timezone

from tasks.models import Task, TaskEvent, TaskEventKind, TaskKind, TaskStatus

from . import insights

CALIBRATION_DAYS = 90     # how far back estimate accuracy looks
MIN_SAMPLES = 3           # finished tasks needed before a person's ratio is used
RATIO_LIMITS = (0.5, 3.0)  # one wild task shouldn't triple everyone's estimates
MAX_PLAN_TASKS = 30


def today() -> date:
    return timezone.localdate()


# ---------------------------------------------------------------- estimate accuracy
@dataclass
class EstimateRow:
    user: object
    samples: int
    planned: int           # task-days estimated
    actual: int            # task-days it really took
    by_kind: dict = field(default_factory=dict)   # kind -> ratio, when 2+ samples
    worst: list = field(default_factory=list)     # [(title, planned, actual)]

    @property
    def username(self) -> str:
        return self.user.get_username()

    @property
    def ratio(self) -> float:
        return self.actual / self.planned if self.planned else 1.0

    @property
    def trusted(self) -> bool:
        return self.samples >= MIN_SAMPLES

    @property
    def usable_ratio(self) -> float:
        """The ratio the scope check applies: only with enough samples, and clamped."""
        if not self.trusted:
            return 1.0
        return min(RATIO_LIMITS[1], max(RATIO_LIMITS[0], self.ratio))

    @property
    def summary(self) -> str:
        if not self.trusted:
            return f"Only {self.samples} finished task{'s' if self.samples != 1 else ''} to go on"
        pct = round((self.ratio - 1) * 100)
        if abs(pct) < 10:
            return "Estimates are about right"
        return f"Tasks take {abs(pct)}% {'longer' if pct > 0 else 'less time'} than estimated"

    def as_dict(self) -> dict:
        return {"username": self.username, "finished_tasks": self.samples,
                "estimated_task_days": self.planned, "actual_task_days": self.actual,
                "actual_over_estimate": round(self.ratio, 2), "trusted": self.trusted,
                "summary": self.summary, "by_kind": {k: round(v, 2) for k, v in self.by_kind.items()},
                "worst": [{"task": t, "estimated_days": p, "actual_days": a} for t, p, a in self.worst]}


def estimate_accuracy(users) -> list[EstimateRow]:
    """For each person: their finished tasks (last 90 days) that have a start and a finish
    in the activity log, estimated days vs. the days from first 'In progress' to 'Complete'."""
    users = list(users)
    since = timezone.now() - timedelta(days=CALIBRATION_DAYS)
    tasks = {t.pk: t for t in Task.objects.filter(assignee__in=users, status=TaskStatus.COMPLETE)}
    started, done = {}, {}
    for e in (TaskEvent.objects.filter(task_id__in=list(tasks), kind__in=[TaskEventKind.IN_PROGRESS,
                                                                           TaskEventKind.DONE])
              .order_by("created_at")):
        day = timezone.localtime(e.created_at).date()
        if e.kind == TaskEventKind.IN_PROGRESS:
            started.setdefault(e.task_id, day)
        else:
            done[e.task_id] = (day, e.created_at)  # the last time it was completed
    rows = {u.pk: EstimateRow(user=u, samples=0, planned=0, actual=0) for u in users}
    kinds = defaultdict(lambda: [0, 0, 0])  # (user, kind) -> samples, planned, actual
    for tid, t in tasks.items():
        if tid not in started or tid not in done or done[tid][1] < since:
            continue
        actual = max(1, (done[tid][0] - started[tid]).days + 1)
        r = rows[t.assignee_id]
        r.samples += 1
        r.planned += t.duration_days
        r.actual += actual
        r.worst.append((t.title, t.duration_days, actual))
        k = kinds[(t.assignee_id, t.kind)]
        k[0] += 1
        k[1] += t.duration_days
        k[2] += actual
    for (uid, kind), (n, p, a) in kinds.items():
        if n >= 2 and p:
            rows[uid].by_kind[kind] = a / p
    for r in rows.values():
        r.worst = sorted(r.worst, key=lambda w: w[2] - w[1], reverse=True)[:2]
        r.worst = [w for w in r.worst if w[2] > w[1]]
    return sorted(rows.values(), key=lambda r: (not r.trusted, -r.ratio, r.username))


def ratios(users) -> dict[int, float]:
    """user id -> the factor the scope check multiplies their remaining work by."""
    return {r.user.pk: r.usable_ratio for r in estimate_accuracy(users)}


# ---------------------------------------------------------------- slip warnings
@dataclass
class SlipWarning:
    task: Task
    why: str                      # "overdue", "blocked", "late_start"
    detail: str
    new_end: date
    delay_days: int               # how much later than its scheduled end
    project_delay_days: int       # how much later the project ends (after slack)
    downstream: list = field(default_factory=list)   # titles of tasks that wait on it
    helpers: list = field(default_factory=list)      # usernames who have time to help

    WHY = {"overdue": "Overdue", "blocked": "Blocked", "late_start": "Not started"}

    @property
    def why_label(self) -> str:
        return self.WHY[self.why]

    def as_dict(self) -> dict:
        t = self.task
        return {"task_id": t.pk, "task": t.title, "why": self.why, "detail": self.detail,
                "assignee": t.assignee.username if t.assignee else None,
                "critical": t.is_critical, "scheduled_end": str(t.scheduled_end),
                "likely_end": str(self.new_end), "delay_days": self.delay_days,
                "project_delay_days": self.project_delay_days,
                "waiting_on_it": self.downstream, "could_help": self.helpers}


def _dependents(tasks) -> dict[int, set[int]]:
    out = defaultdict(set)
    for t in tasks:
        for d in t.depends_on.all():
            out[d.pk].add(t.pk)
    return out


def _downstream(tid, dependents) -> set[int]:
    seen, stack = set(), [tid]
    while stack:
        for n in dependents[stack.pop()] - seen:
            seen.add(n)
            stack.append(n)
    return seen


def _engine_end(tasks: list[Task], start: date, finish_on: dict[int, date]) -> date | None:
    """The project's end per Orion's scheduling engine, if the tasks in `finish_on`
    end on those dates instead (each one's start moved so it ends then)."""
    from scheduling import Scheduler, TaskNode
    nodes = []
    for t in tasks:
        es = t.planned_start
        if t.pk in finish_on:
            es = finish_on[t.pk] - timedelta(days=t.duration_days - 1)
        nodes.append(TaskNode(id=t.pk, duration_days=t.duration_days, earliest_start=es,
                              depends_on=frozenset(d.pk for d in t.depends_on.all())))
    try:
        return Scheduler().compute(start, nodes).project_end
    except Exception:  # a saved schedule never loops, but never break a page over a warning
        return None


def _start_of(tasks, project_start):
    return project_start or min((t.planned_start for t in tasks if t.planned_start), default=today())


def projected_end(tasks: list[Task], warnings: list, project_start: date | None = None) -> date | None:
    """Where the project ends if every warning comes true at once."""
    return _engine_end(tasks, _start_of(tasks, project_start), {w.task.pk: w.new_end for w in warnings})


def slip_warnings(tasks: list[Task], members=(), now: date | None = None,
                  ratio: dict[int, float] | None = None, project_start: date | None = None) -> list[SlipWarning]:
    """Open tasks that will finish after their scheduled end. How far each pushes the
    project is worked out by the scheduling engine, so dependencies and slack count."""
    now = now or today()
    ratio = ratio or {}
    by_id = {t.pk: t for t in tasks}
    deps = _dependents(tasks)
    out = []
    for t in tasks:
        if t.status == TaskStatus.COMPLETE or not t.scheduled_end:
            continue
        left = insights.remaining_days(t) * ratio.get(t.assignee_id, 1.0)
        left_days = max(1, math.ceil(left))
        if t.is_blocked:
            since = timezone.localtime(t.blocked_since).date()
            why = "blocked"
            detail = f"blocked since {since:%b %d}: {t.blocked_reason}"
            new_end = max(t.scheduled_end, now + timedelta(days=left_days))
        elif t.scheduled_end < now:
            why, detail = "overdue", f"was due {t.scheduled_end:%b %d}"
            new_end = now + timedelta(days=left_days - 1)
        elif t.status == TaskStatus.TODO and t.scheduled_start and t.scheduled_start < now:
            why, detail = "late_start", f"should have started {t.scheduled_start:%b %d}"
            new_end = now + timedelta(days=left_days - 1)
        else:
            continue
        delay = (new_end - t.scheduled_end).days
        if delay <= 0 and why != "blocked":
            continue
        down = sorted(_downstream(t.pk, deps), key=lambda i: by_id[i].scheduled_start or now)
        out.append(SlipWarning(task=t, why=why, detail=detail, new_end=new_end,
                               delay_days=max(0, delay), project_delay_days=0,
                               downstream=[by_id[i].title for i in down]))
    if out:
        start = _start_of(tasks, project_start)
        base = _engine_end(tasks, start, {})
        for w in out:
            end = _engine_end(tasks, start, {w.task.pk: w.new_end})
            w.project_delay_days = max(0, (end - base).days) if end and base else 0
    if members and out:
        for w in out:
            if w.project_delay_days > 0 or w.why == "blocked":
                cands = insights.assignee_candidates(w.task, members)
                w.helpers = [c.load.username for c in cands
                             if not c.excluded and c.user.pk != w.task.assignee_id][:2]
    out.sort(key=lambda w: (-w.project_delay_days, -w.delay_days, w.task.pk))
    return out


# ---------------------------------------------------------------- progress (client-safe)
def progress_facts(project, tasks: list[Task], days: int = 7, now: date | None = None,
                   warnings: list[SlipWarning] | None = None) -> dict:
    """What a client update can say: no people, no internal blocked reasons."""
    now = now or today()
    since = timezone.now() - timedelta(days=days)
    done_ids = set(TaskEvent.objects.filter(project=project, kind=TaskEventKind.DONE,
                                            created_at__gte=since).values_list("task_id", flat=True))
    complete = [t for t in tasks if t.status == TaskStatus.COMPLETE]
    end = max((t.scheduled_end for t in tasks if t.scheduled_end), default=None)
    upcoming = sorted((t for t in tasks if t.status == TaskStatus.TODO and t.scheduled_start
                       and t.scheduled_start <= now + timedelta(days=14)),
                      key=lambda t: t.scheduled_start)
    warnings = warnings if warnings is not None else slip_warnings(tasks, now=now,
                                                                   project_start=project.start_date)
    risks = [{"task": w.task.title, "pushes_project_end_by_days": w.project_delay_days,
              "kind": "waiting on something" if w.why == "blocked" else "running late"}
             for w in warnings if w.project_delay_days > 0]
    return {
        "project": project.name, "days_covered": days,
        "percent_complete": round(100 * len(complete) / len(tasks)) if tasks else 0,
        "tasks_total": len(tasks), "tasks_complete": len(complete),
        # Bug tickets are internal: the client sees a count, not their titles.
        "finished_recently": [t.title for t in tasks if t.pk in done_ids and t.status == TaskStatus.COMPLETE
                              and t.kind != TaskKind.BUG],
        "bugs_fixed_recently": sum(1 for t in tasks if t.pk in done_ids and t.status == TaskStatus.COMPLETE
                                   and t.kind == TaskKind.BUG),
        "in_progress": [t.title for t in tasks if t.status == TaskStatus.IN_PROGRESS and t.kind != TaskKind.BUG],
        "coming_up": [{"task": t.title, "starts": str(t.scheduled_start)}
                      for t in upcoming if t.kind != TaskKind.BUG][:5],
        "expected_end": str(end) if end else None,
        "deadline": str(project.deadline) if getattr(project, "deadline", None) else None,
        "risks": risks,
    }


def draft_client_update(facts: dict) -> str:
    """A plain draft the PM edits, when there's no AI model."""
    lines = [f"Hi, here's where {facts['project']} stands: {facts['percent_complete']}% done "
             f"({facts['tasks_complete']} of {facts['tasks_total']} tasks)."]
    if facts["finished_recently"]:
        lines.append(f"Finished in the last {facts['days_covered']} days: "
                     + ", ".join(facts["finished_recently"]) + ".")
    if facts["bugs_fixed_recently"]:
        n = facts["bugs_fixed_recently"]
        lines.append(f"We also fixed {n} bug{'s' if n != 1 else ''}.")
    if facts["in_progress"]:
        lines.append("In progress now: " + ", ".join(facts["in_progress"]) + ".")
    if facts["coming_up"]:
        lines.append("Coming up next: " + ", ".join(c["task"] for c in facts["coming_up"]) + ".")
    if facts["risks"]:
        worst = max(r["pushes_project_end_by_days"] for r in facts["risks"])
        lines.append(f"Heads up: a few items are running behind and could move the finish date by "
                     f"up to {worst} day{'s' if worst != 1 else ''}. We'll confirm as soon as we know more.")
    if facts["expected_end"]:
        d = date.fromisoformat(facts["expected_end"])
        lines.append(f"We're currently on track to finish on {d:%B} {d.day}.")
    return "\n\n".join(lines)


# ---------------------------------------------------------------- Gantt report triage
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug",
                                       "sep", "oct", "nov", "dec"], start=1)}
_DATE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b"
                   r"|\b(\d{1,2})/(\d{1,2})\b", re.I)


def dates_in(text: str, year: int) -> set[date]:
    out = set()
    for m in _DATE.finditer(text or ""):
        try:
            if m.group(1):
                out.add(date(year, _MONTHS[m.group(1)[:3].lower()], int(m.group(2))))
            else:
                out.add(date(year, int(m.group(3)), int(m.group(4))))
        except ValueError:
            pass
    return out


@dataclass
class Cause:
    task: Task
    score: float
    reasons: list[str]

    def as_dict(self) -> dict:
        return {"task_id": self.task.pk, "task": self.task.title, "reasons": self.reasons}


def triage_reports(reports, tasks: list[Task]) -> dict[int, list[Cause]]:
    """report id -> the tasks most likely behind it, best first (at most 3)."""
    by_id = {t.pk: t for t in tasks}
    tw = {t.pk: insights.words(t.title) for t in tasks}
    out = {}
    for r in reports:
        rw = insights.words(r.message)
        mentioned_dates = dates_in(r.message, r.created_at.year)
        moved = defaultdict(list)
        for e in TaskEvent.objects.filter(project_id=r.project_id, kind=TaskEventKind.RESCHEDULED,
                                          created_at__lte=r.created_at,
                                          created_at__gte=r.created_at - timedelta(days=14)):
            moved[e.task_id].append(e)
        causes = []
        for t in tasks:
            score, reasons = 0.0, []
            overlap = rw & tw[t.pk]
            if overlap:
                score += 2 * len(overlap) / max(1, len(tw[t.pk]))
                reasons.append("named in the report")
            if mentioned_dates & {t.scheduled_start, t.scheduled_end, t.planned_start, t.planned_end}:
                score += 1
                reasons.append("a date in the report matches its dates")
            if t.moved_by_dependencies and (overlap or score):
                late = max((d for d in t.depends_on.all() if d.scheduled_end),
                           key=lambda d: d.scheduled_end, default=None)
                if late:
                    reasons.append(f"it was planned for {t.planned_start:%b %d} but waits for "
                                   f"“{late.title}”, which ends {late.scheduled_end:%b %d}")
                    score += 1.5
            if t.pk in moved:
                ev = moved[t.pk][-1]
                reasons.append(f"its end date moved from {date.fromisoformat(ev.old_value):%b %d} to "
                               f"{date.fromisoformat(ev.new_value):%b %d} just before the report")
                score += 1 if (overlap or score) else 0.5
            if score > 0:
                causes.append(Cause(task=t, score=score, reasons=reasons))
        causes.sort(key=lambda c: -c.score)
        out[r.pk] = causes[:3]
    return out


# ---------------------------------------------------------------- plain-text parsing (no AI)
_DURATION = re.compile(r"\b(\d{1,3})\s*(d|day|days|w|wk|week|weeks)\b", re.I)
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _duration(text):
    m = _DURATION.search(text)
    if not m:
        return None, text
    n = int(m.group(1)) * (7 if m.group(2).lower().startswith("w") else 1)
    return max(1, min(365, n)), (text[:m.start()] + text[m.end():])


def parse_task_text(text: str, members, tasks: list[Task], project_start: date,
                    now: date | None = None) -> dict:
    """Best-effort Add task fields from a sentence. The person checks them before saving."""
    now = now or today()
    raw = " ".join((text or "").split())
    low = raw.lower()
    days, rest = _duration(raw)

    assignee = None
    for u in members:
        names = {u.get_username().lower()} | ({u.first_name.lower()} if u.first_name else set())
        for n in names:
            if n and re.search(rf"\b{re.escape(n)}\b", low):
                assignee = u
                rest = re.sub(rf"(?i)\b(assigned to|for|by)?\s*{re.escape(n)}\b('s)?", "", rest)
                break
        if assignee:
            break

    deps = []
    after = re.search(r"(?i)\b(after|once|when|following)\b(.*)", rest)
    if after:
        clause = after.group(2).lower()
        for t in sorted(tasks, key=lambda t: -len(t.title)):
            tl = t.title.lower()
            if tl in clause or (insights.words(tl) and insights.words(tl) <= insights.words(clause)):
                deps.append(t)
        rest = rest[:after.start()]

    start = None
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", raw)
    if m:
        try:
            start = date.fromisoformat(m.group(1))
        except ValueError:
            pass
        rest = rest.replace(m.group(1), "")
    elif "tomorrow" in low:
        start = now + timedelta(days=1)
    else:
        for i, wd in enumerate(_WEEKDAYS):
            if re.search(rf"\b{wd}\b", low):
                start = now + timedelta(days=(i - now.weekday()) % 7 or 7)
                break
    if start is None and deps:
        ends = [d.scheduled_end for d in deps if d.scheduled_end]
        start = max(ends) + timedelta(days=1) if ends else None
    start = max(start or now, project_start)

    title = re.sub(r"(?i)\b(starting|on|tomorrow|next|this|takes?|taking|in|about|around|for)\s*$", "", rest)
    title = re.sub(r"(?i)\b(tomorrow|" + "|".join(_WEEKDAYS) + r")\b", "", title)
    title = re.sub(r"\s+([,.;:])", r"\1", " ".join(title.split())).strip(" ,.;:-")
    if assignee and " " in title:  # "ana writes the copy" -> "Write the copy"
        first, rest_of = title.split(" ", 1)
        verb = first.lower()
        if verb in ("will", "should", "can", "to"):
            title = rest_of
        elif verb == "does":
            title = "Do " + rest_of
        elif re.fullmatch(r"[a-z]{3,}(sh|ch|x|ss)es", verb):
            title = verb[:-2] + " " + rest_of
        elif re.fullmatch(r"[a-z]{3,}s", verb) and not verb.endswith("ss"):
            title = verb[:-1] + " " + rest_of
    title = (title[:1].upper() + title[1:])[:200] if title else raw[:200]
    kind = TaskKind.BUG if re.match(r"(?i)\s*(bug|fix)\b", raw) else TaskKind.TASK
    days = days or 1
    return {"title": title, "start_date": start, "end_date": start + timedelta(days=days - 1),
            "assignee_id": assignee.pk if assignee else None,
            "depends_on_ids": [d.pk for d in deps], "kind": kind, "description": ""}


_BULLET = re.compile(r"^\s*([-*•·]|\d+[.)])\s*")


def parse_brief_lines(brief: str) -> list[dict]:
    """Without an AI model: every bullet/line of the brief that looks like work becomes a task."""
    out = []
    lines = (brief or "").splitlines()
    if any(_BULLET.match(l) for l in lines):  # a bulleted brief: headings and prose aren't tasks
        lines = [l for l in lines if _BULLET.match(l)]
    for line in lines:
        line = _BULLET.sub("", line).strip()
        if len(line) < 3 or line.endswith(":") or len(line) > 160:
            continue
        days, rest = _duration(line)
        title = " ".join(re.sub(r"[()\[\]]", " ", rest).split()).strip(" ,.;:-")
        if title:
            out.append({"key": len(out) + 1, "title": title[:200], "description": "",
                        "duration_days": days or 1, "depends_on_keys": [], "assignee": None})
        if len(out) >= MAX_PLAN_TASKS:
            break
    return out


def guess_plan_dependencies(rows: list[dict]) -> list[dict]:
    """Without an AI model: a draft task waits for the tasks of the phase just before it
    (planning -> building -> checking -> shipping) that are about the same thing. A
    shipping task with nothing in common waits for the last checking tasks."""
    info = [(r, insights.words(r["title"])) for r in rows]
    phases = {r["key"]: insights.phase_of(w) for r, w in info}
    for r, w in info:
        p = phases[r["key"]]
        if not p:
            continue
        for prev in range(p - 1, -1, -1):
            same = [o["key"] for o, ow in info if phases[o["key"]] == prev and o is not r
                    and insights.subject(w) & insights.subject(ow)]
            if not same and p == 3 and prev == 2:
                same = [o["key"] for o, _ in info if phases[o["key"]] == 2]
            if same:
                r["depends_on_keys"] = sorted(set(r["depends_on_keys"]) | set(same))
                break
    return rows


def lay_out_plan(rows: list[dict], start: date) -> list[dict]:
    """Give each draft task a start date: the plan's start, or the day after the last of
    the tasks it waits for ends. Dependencies that would loop are dropped first."""
    by_key = {r["key"]: r for r in rows}
    done, order, visiting = set(), [], set()

    def visit(k):
        if k in done:
            return
        visiting.add(k)
        keep = []
        for d in by_key[k]["depends_on_keys"]:
            if d in by_key and d != k and d not in visiting:
                visit(d)
                keep.append(d)
        by_key[k]["depends_on_keys"] = keep
        visiting.discard(k)
        done.add(k)
        order.append(k)

    for r in rows:
        visit(r["key"])
    for k in order:
        r = by_key[k]
        ends = [by_key[d]["end_date"] for d in r["depends_on_keys"]]
        r["start_date"] = max([start] + [e + timedelta(days=1) for e in ends])
        r["end_date"] = r["start_date"] + timedelta(days=r["duration_days"] - 1)
    return rows
