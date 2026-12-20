"""What Jeeves contributes, by skill and version (ADR 0117). Read-only, by code, no model.

Built on the decisions of ``jeeves.orchestration.decisions`` (ADR 0116) and the booked model
calls (``AiCall``):

- **per skill and version**: decisions with the human sample size, unchanged acceptance, edit
  rate, rule approvals, failures (failed executions plus runs that ended in an error) and the
  average booked cost per completed run;
- **each charge once**: a call is allocated to the run its ``run_urn`` names (a skill run or an
  agent run's own calls; the skill steps of an agent book under their own runs), everything
  else is "nicht zugeordnet". Allocated plus unallocated is the total booked in the window;
  ``AgentRun.cost_eur``, which already contains its steps, is never added;
- **unknown and small**: decisions whose run or version is unknown form their own row
  ("unbekannt"); a human sample below ``SMALL_SAMPLE`` is marked; no denominator means
  ``None`` ("Keine Daten"), never 0 %;
- **unusual changes**: when a skill's newest version differs from the one before by at least
  ``UNUSUAL_POINTS`` percentage points of acceptance, both with a sufficient sample, the row
  links the decisions behind it (the newest version's edits and rejections);
- **time estimates** only from a baseline the person typed (``ContributionBaseline``):
  executed proposals × minutes by hand − human decisions × review minutes. Labelled as an
  estimate, omitted without a baseline.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.ai.models import AiCall
from jeeves.skills.models import SkillRun

from . import decisions
from .models import ContributionBaseline, Decision

WINDOWS = (7, 30, 90)
DEFAULT_WINDOW = 30
SMALL_SAMPLE = 5
UNUSUAL_POINTS = 20
UNUSUAL_LINKS = 10
UNKNOWN = ""


def _version_key(version: str):
    """Sort versions numerically where they are numbers ("1.10" after "1.9")."""
    parts = []
    for part in version.split("."):
        parts.append((0, int(part), "") if part.isdigit() else (1, 0, part))
    return parts


def _runs(user, since, until):
    """(skill, version) -> completed runs, and run URN -> (skill, version), for the window."""
    completed: dict[tuple[str, str], int] = defaultdict(int)
    owner: dict[str, tuple[str, str]] = {}
    window = Q(finished_at__gte=since, finished_at__lt=until)
    for run in SkillRun.objects.filter(window, on_behalf_of=user).only(
        "pk", "skill", "skill_version"
    ):
        key = (run.skill, run.skill_version)
        completed[key] += 1
        owner[str(run.urn)] = key
    for run in AgentRun.objects.filter(window, on_behalf_of=user).only(
        "pk", "agent", "agent_version"
    ):
        key = (f"agent:{run.agent}", run.agent_version)
        completed[key] += 1
        owner[str(run.urn)] = key
    return completed, owner


def _costs(owner, since, until):
    """(skill, version) -> booked cost of its runs' calls, and the unallocated rest. Every call
    in the window is counted exactly once."""
    allocated: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    unallocated = Decimal(0)
    total = Decimal(0)
    calls = AiCall.objects.filter(created_at__gte=since, created_at__lt=until, cost_eur__gt=0)
    for run_urn, cost in calls.values_list("run_urn", "cost_eur"):
        total += cost
        key = owner.get(run_urn)
        if key is None:
            unallocated += cost
        else:
            allocated[key] += cost
    return allocated, unallocated, total


def _percent(value):
    return None if value is None else round(100 * value)


def report(user, days: int = DEFAULT_WINDOW, now=None) -> dict:
    days = days if days in WINDOWS else DEFAULT_WINDOW
    now = now or timezone.now()
    since, until = now - timedelta(days=days), now + timedelta(seconds=1)
    rows_qs = Decision.objects.filter(on_behalf_of=user, proposed_at__gte=since)
    completed, owner = _runs(user, since, until)
    allocated, unallocated, booked = _costs(owner, since, until)
    errors: dict[tuple[str, str], int] = defaultdict(int)
    for skill, version in SkillRun.objects.filter(
        on_behalf_of=user,
        finished_at__gte=since,
        finished_at__lt=until,
        status=SkillRun.Status.ERROR,
    ).values_list("skill", "skill_version"):
        errors[(skill, version)] += 1
    for agent, version in AgentRun.objects.filter(
        on_behalf_of=user,
        finished_at__gte=since,
        finished_at__lt=until,
        status=AgentRun.Status.ERROR,
    ).values_list("agent", "agent_version"):
        errors[(f"agent:{agent}", version)] += 1

    keys = set(rows_qs.values_list("skill", "version").distinct())
    keys |= set(completed) | {k for k, v in allocated.items() if v}
    baselines = {b.skill: b for b in ContributionBaseline.objects.filter(on_behalf_of=user)}
    by_skill: dict[str, list[dict]] = defaultdict(list)
    for skill, version in keys:
        totals = decisions.totals(rows_qs.filter(skill=skill, version=version))
        runs = completed.get((skill, version), 0)
        cost = allocated.get((skill, version), Decimal(0))
        baseline = baselines.get(skill)
        saved = None
        if baseline is not None:
            minutes = (
                totals["executed"] * baseline.manual_minutes
                - totals["human"] * baseline.review_minutes
            )
            saved = max(minutes, 0)
        by_skill[skill].append(
            {
                "skill": skill,
                "version": version,
                "unknown": version == UNKNOWN,
                "decisions": totals["total"],
                "sample": totals["human"],
                "small_sample": totals["human"] < SMALL_SAMPLE,
                "acceptance": _percent(totals["acceptance"]),
                "edit_rate": _percent(totals["edit_rate"]),
                "by_rule": totals["by_rule"],
                "failures": totals["execution_failed"] + errors.get((skill, version), 0),
                "runs": runs,
                "cost": cost,
                "cost_per_run": (cost / runs) if runs else None,
                "saved_minutes": saved,
                "unusual": None,
                "totals": totals,
            }
        )

    skills = []
    for skill, versions in by_skill.items():
        versions.sort(key=lambda r: (r["unknown"], _version_key(r["version"])), reverse=True)
        known = [r for r in versions if not r["unknown"]]
        comparison = None
        if len(known) >= 2:
            new, old = known[0], known[1]
            comparison = {"new": new, "old": old}
            if (
                new["acceptance"] is not None
                and old["acceptance"] is not None
                and not new["small_sample"]
                and not old["small_sample"]
                and abs(new["acceptance"] - old["acceptance"]) >= UNUSUAL_POINTS
            ):
                new["unusual"] = {
                    "delta": new["acceptance"] - old["acceptance"],
                    "decisions": list(
                        rows_qs.filter(
                            skill=skill,
                            version=new["version"],
                            outcome__in=(Decision.Outcome.EDITED, Decision.Outcome.REJECTED),
                        )
                        .select_related("proposal")
                        .order_by("-proposed_at")[:UNUSUAL_LINKS]
                    ),
                }
        baseline = baselines.get(skill)
        skills.append(
            {
                "skill": skill,
                "versions": versions,
                "comparison": comparison,
                "baseline": baseline,
                "decisions": sum(r["decisions"] for r in versions),
            }
        )
    skills.sort(key=lambda s: (-s["decisions"], s["skill"]))
    all_totals = decisions.totals(rows_qs)
    estimated = [
        r["saved_minutes"] for s in skills for r in s["versions"] if r["saved_minutes"] is not None
    ]
    return {
        "days": days,
        "windows": WINDOWS,
        "skills": skills,
        "totals": all_totals,
        "acceptance": _percent(all_totals["acceptance"]),
        "unknown": all_totals["unknown_version"],
        "booked": booked,
        "allocated": booked - unallocated,
        "unallocated": unallocated,
        "saved_minutes": sum(estimated) if estimated else None,
        "small_sample": SMALL_SAMPLE,
    }


class BaselineError(Exception):
    pass


def set_baseline(user, skill: str, manual_minutes: int, review_minutes: int):
    """The person's own estimate for a skill; ``manual_minutes`` 0 removes it."""
    skill = (skill or "").strip()[:64]
    if not skill:
        raise BaselineError("no skill")
    if manual_minutes < 0 or review_minutes < 0 or manual_minutes > 24 * 60:
        raise BaselineError("out of range")
    if manual_minutes == 0:
        ContributionBaseline.objects.filter(on_behalf_of=user, skill=skill).delete()
        return None
    baseline, _ = ContributionBaseline.objects.update_or_create(
        on_behalf_of=user,
        skill=skill,
        defaults={"manual_minutes": manual_minutes, "review_minutes": review_minutes},
    )
    return baseline
