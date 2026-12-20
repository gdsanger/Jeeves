"""Rule simulation pages (ADR 0118). Everything goes through
``jeeves.orchestration.rule_simulation``; nothing here changes a rule."""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from jeeves.orchestration import rule_simulation as simulation
from jeeves.orchestration.models import RuleSimulation
from jeeves.skills.models import SkillRun


def _skills(user) -> list[str]:
    return sorted(
        SkillRun.objects.filter(on_behalf_of=user).values_list("skill", flat=True).distinct()
    )


def _pretty(rules) -> str:
    return json.dumps(rules, indent=2, ensure_ascii=False)


@login_required
def rule_simulation_start(request):
    skill = request.GET.get("skill", "").strip()
    return render(
        request,
        "web/rule_simulation.html",
        {
            "nav": "control",
            "skills": _skills(request.user),
            "skill": skill,
            "days": 30,
            "windows": simulation.WINDOWS,
            "candidate": _pretty(simulation.active_set(skill)) if skill else "",
            "recent": RuleSimulation.objects.filter(on_behalf_of=request.user)[:10],
        },
    )


@login_required
@require_POST
def rule_simulation_run(request):
    skill = request.POST.get("skill", "").strip()[:64]
    text = request.POST.get("candidate", "")
    try:
        days = int(request.POST.get("days", 30))
    except ValueError:
        days = 30
    try:
        result = simulation.preview(skill, text, days=days, user=request.user)
    except simulation.SimulationError as exc:
        messages.error(
            request,
            _("Der Kandidat ist nicht gültig: %(why)s")
            % {"why": "; ".join(exc.details) or exc.reason},
        )
        return render(
            request,
            "web/rule_simulation.html",
            {
                "nav": "control",
                "skills": _skills(request.user),
                "skill": skill,
                "days": days,
                "windows": simulation.WINDOWS,
                "candidate": text,
                "recent": RuleSimulation.objects.filter(on_behalf_of=request.user)[:10],
            },
            status=400,
        )
    return redirect("web:rule_simulation", pk=result.pk)


@login_required
def rule_simulation_detail(request, pk: int):
    sim = get_object_or_404(RuleSimulation, pk=pk, on_behalf_of=request.user)
    return render(
        request,
        "web/rule_simulation.html",
        {
            "nav": "control",
            "skills": _skills(request.user),
            "skill": sim.skill,
            "days": sim.days,
            "windows": simulation.WINDOWS,
            "candidate": _pretty(sim.candidate),
            "sim": sim,
            "fresh": simulation.is_fresh(sim),
            "active": simulation.active_set(sim.skill),
            "recent": RuleSimulation.objects.filter(on_behalf_of=request.user)[:10],
        },
    )
