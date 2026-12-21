"""Start and inspect an advisory capability check on an owned source."""

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from jeeves.orchestration import capability_checks, capability_observations
from jeeves.orchestration.models import Task

_SOURCE_URL = {
    "case": "web:case",
    "matter": "web:matter",
    "support": "web:support_case",
    "proposal": "web:proposal",
}


@login_required
@require_http_methods(["GET", "POST"])
def check(request, kind, pk):
    source = capability_checks.source_for(kind, pk, request.user)
    if source is None:
        raise Http404
    if request.method == "POST":
        capability_checks.start(
            source, user=request.user, hint=request.POST.get("hint", "").strip()
        )
        return redirect("web:capability_check", kind=kind, pk=pk)
    task = capability_checks.latest(source, request.user)
    result = task.result if task and task.status == Task.Status.DONE else {}
    gap = result.get("status") == "gap"
    return render(
        request,
        "web/capability_check.html",
        {
            "source": source,
            "source_url": reverse(_SOURCE_URL[kind], args=[pk]),
            "task": task,
            "running": task is not None and task.status in Task.OPEN,
            "result": result,
            "recorded": capability_observations.recorded(task, request.user) if gap else None,
            "groups": capability_observations.groups(request.user) if gap else (),
            "title_limit": capability_observations.TITLE_LIMIT,
            "hint_limit": capability_checks.HINT_LIMIT,
        },
    )
