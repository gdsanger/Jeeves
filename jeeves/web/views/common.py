"""Helpers several view modules share: problem messages and the person's own proposals.

Imports no other view module, so every area can import it without a cycle.
"""

from __future__ import annotations

from django.contrib import messages
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.orchestration import service as orchestration

PROBLEM_MESSAGES = {
    "stale": gettext_lazy("Der Vorschlag hat sich inzwischen geändert. Bitte noch einmal ansehen."),
    "expired": gettext_lazy("Der Vorschlag ist abgelaufen."),
    "not_pending": gettext_lazy("Der Vorschlag ist nicht mehr offen."),
    "not_open": gettext_lazy("Der Vorschlag ist nicht mehr offen."),
    "not_unclear": gettext_lazy("Nur ein unklarer Vorschlag lässt sich verwerfen."),
    "not_mail": gettext_lazy("Diese Aktion hat keinen Mailtext."),
    "mail_empty": gettext_lazy("Der Mailtext ist leer."),
    "mail_too_long": gettext_lazy("Der Mailtext ist zu lang."),
    "not_reproposable": gettext_lazy(
        "Dieser Vorschlag lässt sich nicht erneut vorschlagen: eine Aktion könnte schon "
        "geschrieben haben."
    ),
    "already_reproposed": gettext_lazy("Dieser Vorschlag wurde schon erneut vorgeschlagen."),
    "not_attachable": gettext_lazy("An diese Aktion lassen sich keine Dateien anhängen."),
    "no_file": gettext_lazy("Keine Datei ausgewählt."),
    "file_too_large": gettext_lazy("Die Datei ist zu groß."),
    "file_empty": gettext_lazy("Die Datei ist leer."),
    "too_many_files": gettext_lazy("Höchstens 10 Dateien je Mail."),
    "files_too_large": gettext_lazy(
        "Zusammen sind die Dateien zu groß für eine Mail (höchstens etwa 3 MB)."
    ),
}


def _own_proposals(request):
    return Proposal.objects.filter(on_behalf_of=request.user)


def _report(request, exc: approvals.ProposalError) -> None:
    messages.error(request, PROBLEM_MESSAGES.get(exc.reason, str(exc)))


def _offer_problem(request, exc: orchestration.OfferError) -> None:
    messages.error(
        request,
        {
            "not_offered": _("Das steht nicht mehr zur Auswahl."),
            "unknown": _("Das gibt es nicht (mehr)."),
            "already_running": _("Die Datei ist dort schon in Arbeit."),
            "mail_running": _("Die Mail ist dort schon in Arbeit."),
        }.get(exc.reason, str(exc)),
    )


TODO_PROBLEMS = {
    "empty": gettext_lazy("Die Aufgabe ist leer."),
    "too_long": gettext_lazy("Die Aufgabe ist zu lang."),
    "not_open": gettext_lazy("Die Aufgabe ist nicht mehr offen."),
    "already_open": gettext_lazy("Die Aufgabe ist schon offen."),
    "no_reminder_skill": gettext_lazy("Für Erinnerungsmails ist kein Skill eingerichtet."),
    "mailbox": gettext_lazy("Dieses Postfach steht nicht zur Verfügung."),
    "recipient": gettext_lazy("Die Empfängeradresse ist ungültig."),
}
