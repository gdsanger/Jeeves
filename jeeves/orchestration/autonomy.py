"""Degree of autonomy: how much of Jeeves' finished work needed the person (ADR 0045).

Read-only, counted by code from tasks, proposals and the audit log; no model, nothing stored.

The unit is a **case**:

- every finished task (done or failed) of the person, by ``finished_at``; helper runs that only
  order a list of suggestions (``Followup.RANK_SUGGESTIONS``) or read an image for the index
  (``Followup.READ_UPLOAD``, ADR 0047) or write a skill draft in the Studio
  (``Followup.AUTHOR_SKILL``, ADR 0068) are not counted;
- every proposal that belongs to no skill or agent run (reconcilers), by ``created_at``.

A case **needed you** if any of its proposals waited for a person or a person decided it
(approved, corrected, rejected, discarded, left to expire), if a run ended unclear, or if it
failed (run, task or an executed action). Everything else ran on its own: no proposal at all, or
only category A proposals approved by rule and executed without error.

Notices ("Braucht dich" pointers, ADR 0036) are not cases: they report the state of a business
application, not work Jeeves did. A task a person starts from a notice (Sentry analysis) is.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.skills.models import SkillRun

from .models import Task

# Why a case needed the person, most telling first. A case gets exactly one reason.
REASONS = ("unclear", "failed", "rejected", "corrected", "expired", "waiting", "approved")

WINDOW_DAYS = 30
# A skill is a candidate for category A once it ran this often in the window and every case
# that needed the person was approved unchanged (or still waits for a decision).
CANDIDATE_MIN_CASES = 5

_RUN_TYPES = ("run", "agentrun")


@dataclass
class Case:
    key: str
    when: object
    name: str
    reasons: set[str] = field(default_factory=set)

    @property
    def needed_you(self) -> bool:
        return bool(self.reasons)

    @property
    def reason(self) -> str:
        return next((r for r in REASONS if r in self.reasons), "")


def _proposal_reasons(proposal: Proposal, corrected: set[str]) -> set[str]:
    status = proposal.status
    reasons: set[str] = set()
    if str(proposal.urn) in corrected:
        reasons.add("corrected")
    if status in (Proposal.Status.UNCLEAR, Proposal.Status.DISMISSED, Proposal.Status.FOLDED):
        reasons.add("unclear")
    elif status == Proposal.Status.PENDING:
        reasons.add("waiting")
    elif status == Proposal.Status.REJECTED:
        reasons.add("rejected")
    elif status == Proposal.Status.EXPIRED:
        reasons.add("expired")
    elif status == Proposal.Status.FAILED:
        reasons.add("failed")
    if proposal.decided_by_id and status in (
        Proposal.Status.APPROVED,
        Proposal.Status.EXECUTED,
        Proposal.Status.FAILED,
    ):
        reasons.add("approved")
    return reasons


def _task_reasons(task: Task) -> set[str]:
    if task.status == Task.Status.FAILED or task.result_status == "error":
        return {"failed"}
    if task.result_status == "unclear":
        return {"unclear"}
    return set()


def cases(user, since) -> list[Case]:
    """All cases of ``user`` since ``since``, oldest first."""
    tasks = list(
        Task.objects.filter(
            on_behalf_of=user,
            status__in=(Task.Status.DONE, Task.Status.FAILED),
            finished_at__gte=since,
        )
        .exclude(kind=Task.Kind.CHAT)
        .exclude(
            followup__in=(
                Task.Followup.RANK_SUGGESTIONS,
                Task.Followup.READ_UPLOAD,
                Task.Followup.AUTHOR_SKILL,
            )
        )
    )
    task_urns = [str(t.urn) for t in tasks]
    run_to_task: dict[str, str] = {}
    for run in SkillRun.objects.filter(task_urn__in=task_urns).only("pk", "task_urn"):
        run_to_task[str(run.urn)] = run.task_urn
    for run in AgentRun.objects.filter(task_urn__in=task_urns).only("pk", "task_urn"):
        run_to_task[str(run.urn)] = run.task_urn

    by_task = {str(t.urn): Case(str(t.urn), t.finished_at, t.name, _task_reasons(t)) for t in tasks}
    proposals = list(Proposal.objects.filter(on_behalf_of=user, run_urn__in=list(run_to_task)))
    standalone = [
        p
        for p in Proposal.objects.filter(on_behalf_of=user, created_at__gte=since)
        if p.run_urn.split(":")[1:2] and p.run_urn.split(":")[1] not in _RUN_TYPES
    ]
    corrected = set(
        AuditEntry.objects.filter(
            action="approvals.corrected",
            object_urn__in=[str(p.urn) for p in proposals + standalone],
        ).values_list("object_urn", flat=True)
    )
    for proposal in proposals:
        by_task[run_to_task[proposal.run_urn]].reasons |= _proposal_reasons(proposal, corrected)
    result = list(by_task.values())
    result += [
        Case(str(p.urn), p.created_at, p.skill, _proposal_reasons(p, corrected)) for p in standalone
    ]
    result.sort(key=lambda c: c.when)
    return result


def _figure(selected: list[Case]) -> dict:
    total = len(selected)
    needed = sum(1 for c in selected if c.needed_you)
    autonomous = total - needed
    return {
        "total": total,
        "autonomous": autonomous,
        "needed": needed,
        "percent": round(100 * autonomous / total) if total else None,
    }


def _today_start(now):
    today = timezone.localtime(now).date()
    return timezone.make_aware(
        timezone.datetime(today.year, today.month, today.day), timezone.get_current_timezone()
    )


def overview(user, now=None) -> dict:
    """Today, 7 and 30 days, the trend against the 7 days before, why work needed the person,
    and the figure per skill (30 days) with candidates for category A."""
    now = now or timezone.now()
    since = now - timedelta(days=WINDOW_DAYS)
    all_cases = cases(user, since)

    def between(start, end=None):
        return [c for c in all_cases if c.when >= start and (end is None or c.when < end)]

    week = _figure(between(now - timedelta(days=7)))
    previous = _figure(between(now - timedelta(days=14), now - timedelta(days=7)))
    trend = None
    if week["percent"] is not None and previous["percent"] is not None:
        trend = week["percent"] - previous["percent"]

    reasons: dict[str, int] = defaultdict(int)
    skills: dict[str, list[Case]] = defaultdict(list)
    for case in all_cases:
        if case.needed_you:
            reasons[case.reason] += 1
        skills[case.name].append(case)

    per_skill = []
    for name, selected in skills.items():
        figure = _figure(selected)
        needed_reasons = {c.reason for c in selected if c.needed_you}
        figure.update(
            name=name,
            reasons=sorted(
                ((r, sum(1 for c in selected if c.reason == r)) for r in needed_reasons),
                key=lambda item: REASONS.index(item[0]),
            ),
            candidate=figure["total"] >= CANDIDATE_MIN_CASES
            and "approved" in needed_reasons
            and needed_reasons <= {"approved", "waiting"},
        )
        per_skill.append(figure)
    per_skill.sort(key=lambda f: (-f["needed"], -f["total"], f["name"]))

    return {
        "today": _figure(between(_today_start(now))),
        "week": week,
        "month": _figure(all_cases),
        "previous_week": previous,
        "trend": trend,
        "trend_abs": abs(trend) if trend is not None else None,
        "reasons": [(r, reasons[r]) for r in REASONS if reasons.get(r)],
        "skills": per_skill,
        "candidates": [f["name"] for f in per_skill if f["candidate"]],
        "window_days": WINDOW_DAYS,
    }
