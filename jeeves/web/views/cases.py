"""Cases Christian starts himself (ADR 0110): "Neuer Fall", the list and one case.

No business logic here: everything goes through ``jeeves.orchestration.casework``.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from jeeves.orchestration import casework
from jeeves.orchestration import service as orchestration
from jeeves.orchestration.models import CaseBrief, Task

from ..forms import CaseBriefForm

PROBLEMS = {
    "empty": gettext_lazy("Was soll der Fallbearbeiter tun?"),
    "too_long": gettext_lazy("Der Auftrag ist zu lang."),
}


@login_required
def cases(request):
    if request.method == "POST":
        form = CaseBriefForm(request.POST, request.FILES)
        if form.is_valid():
            data = form.cleaned_data
            try:
                brief, refused = casework.start_brief(
                    data["text"],
                    by_user=request.user,
                    files=data["files"],
                    contexts=data["contexts"],
                )
            except orchestration.OfferError as exc:
                messages.error(request, PROBLEMS.get(exc.reason, str(exc)))
            else:
                for name, reason in refused:
                    messages.error(
                        request,
                        _("„%(name)s“ nicht übernommen: %(reason)s")
                        % {"name": name, "reason": reason},
                    )
                messages.success(
                    request,
                    _(
                        "Sehr wohl, der Fallbearbeiter übernimmt. Was er herausfindet, steht hier "
                        "in der Fallakte; alles mit Außenwirkung kommt zur Freigabe in den Eingang."
                    ),
                )
                return redirect("web:case", pk=brief.pk)
    else:
        form = CaseBriefForm()
    return render(
        request,
        "web/cases.html",
        {
            "nav": "cases",
            "form": form,
            "labels": casework.label_choices(),
            "rows": casework.briefs(request.user),
        },
        status=400 if form.errors else 200,
    )


@login_required
def case(request, pk: int):
    brief = get_object_or_404(CaseBrief, pk=pk, on_behalf_of=request.user)
    task = casework.brief_task(brief)
    run = casework.brief_run(brief)
    return render(
        request,
        "web/case.html",
        {
            "nav": "cases",
            "brief": brief,
            "running": task is not None and task.status in Task.OPEN,
            "task": task,
            "case_file": casework.case_file(run),
            "case_proposals": casework.case_proposals(run),
        },
    )
