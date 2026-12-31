from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from jeeves.context.models import MatterNote
from jeeves.documents.models import Brand
from jeeves.orchestration.models import SupportCase, Todo
from jeeves.skills.definition import all_skill_folders, disabled_skills, valid_skills


def skill_choices():
    """Skills for the upload bar; helpers, todo skills (they need a todo) and disabled skills
    are left out."""
    hidden = {
        settings.JEEVES_SUGGESTION_SKILL,
        settings.JEEVES_TODO_QUALIFY_SKILL,
        settings.JEEVES_VISION_SKILL,
        settings.JEEVES_SKILL_AUTHOR_SKILL,
    }
    hidden |= {s.name for s in valid_skills() if {"todo", "matter"} & set(s.suggest_for)}
    hidden |= disabled_skills()
    return [("", _("— Vorschläge —"))] + [
        (f.name, f.name) for f in all_skill_folders() if f.name not in hidden
    ]


class UploadForm(forms.Form):
    """A file, optionally with the person's words and a skill. Neither is required: with a
    skill it runs (its label stands in for missing words); without one Jeeves offers the
    fitting skills, guided by the words if there are any (ADR 0067)."""

    file = forms.FileField(label=_("Datei"))
    instruction = forms.CharField(
        label=_("Anweisung"),
        required=False,
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": _("Was soll Jeeves damit tun?")}),
    )
    skill = forms.ChoiceField(label=_("Skill"), required=False, choices=())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["skill"].choices = skill_choices()


class SkillChatForm(forms.Form):
    """Describe a skill, answer Jeeves' questions or ask for a change (ADR 0068)."""

    text = forms.CharField(
        label=_("Beschreibung"),
        max_length=8000,
        widget=forms.Textarea(
            attrs={
                "rows": 4,
                "placeholder": _(
                    "Was soll der Skill tun, wann soll Jeeves ihn anbieten, und soll er etwas "
                    "schreiben (z. B. in KiGis oder Outlook)?"
                ),
            }
        ),
    )


class TodoCaptureForm(forms.Form):
    text = forms.CharField(
        label=_("Aufgabe"),
        max_length=4000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": _(
                    "Was ist zu tun? z. B. „Kalle: TCC-Export hakt, bei Gelegenheit ansehen“"
                ),
                "autocapitalize": "sentences",
            }
        ),
    )


class TodoForm(forms.ModelForm):
    class Meta:
        model = Todo
        fields = [
            "title",
            "description",
            "priority",
            "due_on",
            "follow_up_on",
            "product",
            "estimate_minutes",
            "not_before",
            "blocked_by",
            "splittable",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 8}),
            "due_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "follow_up_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "estimate_minutes": forms.NumberInput(attrs={"min": 5, "max": 960, "step": 5}),
            "not_before": forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
        }

    def clean_estimate_minutes(self):
        value = self.cleaned_data.get("estimate_minutes")
        if value is not None and not 5 <= value <= 960:
            raise forms.ValidationError(_("Zwischen 5 Minuten und 16 Stunden."))
        return value


class SupportCaseForm(forms.ModelForm):
    """The person's refinement of a support case's drafts (ADR 0057)."""

    class Meta:
        model = SupportCase
        fields = ["product", "issue_title", "issue_description", "answer_text", "code_question"]
        widgets = {
            "issue_description": forms.Textarea(attrs={"rows": 16}),
            "answer_text": forms.Textarea(attrs={"rows": 10}),
            "code_question": forms.Textarea(attrs={"rows": 4}),
        }
        help_texts = {
            "product": _("Nach dem Produkt wählen die Regeln Agira-Projekt und Repository."),
            "code_question": _("Was soll die Code-Recherche (nur lesend) im Repository klären?"),
        }


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """Several files in one field (Django's documented pattern); each is checked on its own."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single = super().clean
        if isinstance(data, list | tuple):
            return [single(d, initial) for d in data if d]
        return [single(data, initial)] if data else []


class SupportNewForm(forms.Form):
    """A support case started in the support area (ADR 0078): the request in the person's (or
    the customer's) words, optionally product, files, a matter and an Agira item as reference."""

    text = forms.CharField(
        label=_("Frage oder Problem"),
        max_length=12000,
        widget=forms.Textarea(
            attrs={
                "rows": 7,
                "placeholder": _(
                    "Was ist die Frage, was passiert, was wird erwartet? Du kannst auch die "
                    "Mail oder Nachricht des Kunden hier einfügen."
                ),
            }
        ),
    )
    product = forms.CharField(
        label=_("Produkt (optional)"),
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"list": "support-products", "autocomplete": "off"}),
        help_text=_(
            "Leer lassen, dann schätzt Jeeves es ein. Die Regeln wählen danach "
            "Agira-Projekt und Repository."
        ),
    )
    files = MultipleFileField(
        label=_("Dateien (optional, z. B. Screenshots, Logs)"), required=False
    )
    matter = forms.ChoiceField(label=_("Vorgang (optional)"), required=False, choices=())
    agira_item = forms.IntegerField(
        label=_("Bezug: Agira-Issue Nr. (optional)"), required=False, min_value=1
    )

    def __init__(self, *args, matters=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["matter"].choices = [("", "—")] + [(str(m.urn), m.title) for m in matters]

    def clean_files(self):
        files = self.cleaned_data.get("files") or []
        if len(files) > SupportCase.MAX_FILES:
            raise forms.ValidationError(
                _("Höchstens %(n)d Dateien je Fall.") % {"n": SupportCase.MAX_FILES}
            )
        return files


class SupportAskForm(forms.Form):
    """A follow-up question or change request on a support case (ADR 0078)."""

    text = forms.CharField(
        label=_("Rückfrage an Jeeves"),
        max_length=4000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": _(
                    "z. B. „Ist das bei KiGis 5 auch so?“ oder „Schreib die Antwort förmlicher.“"
                ),
            }
        ),
    )


class SupportAgiraLinkForm(forms.Form):
    """Link a support case with an Agira issue that exists already (ADR 0097)."""

    item = forms.IntegerField(label=_("Agira-Nummer"), min_value=1)


class SupportAnswerMailForm(forms.Form):
    """The answer of a case without a mail as a new mail: mailbox and recipient are the
    person's choice (ADR 0074)."""

    sender = forms.ChoiceField(label=_("Absenden aus"))
    to = forms.EmailField(label=_("An"))
    subject = forms.CharField(label=_("Betreff"), max_length=255)

    def __init__(self, *args, mailboxes=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sender"].choices = [(str(m.urn), m.address) for m in mailboxes]


class ReminderForm(forms.Form):
    """A reminder mail for a todo (ADR 0055): mailbox and recipient are the person's choice."""

    mailbox = forms.ChoiceField(label=_("Absenden aus"))
    to = forms.EmailField(
        label=_("An"),
        widget=forms.EmailInput(attrs={"list": "reminder-addresses", "autocomplete": "email"}),
    )
    to_name = forms.CharField(
        label=_("Name (für die Anrede, optional)"), max_length=200, required=False
    )
    hint = forms.CharField(
        label=_("Was soll drinstehen? (optional)"),
        max_length=1000,
        required=False,
        widget=forms.Textarea(
            attrs={"rows": 3, "placeholder": _("z. B. „freundlich nachfragen, Stand bis Freitag“")}
        ),
    )
    follow_up_on = forms.DateField(
        label=_("Wiedervorlage am (optional)"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def __init__(self, *args, mailboxes=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.mailboxes = {str(m.pk): m for m in mailboxes}
        self.fields["mailbox"].choices = [
            (str(m.pk), f"{m.address} ({m.connection.name})") for m in mailboxes
        ]

    def clean_mailbox(self):
        return self.mailboxes[self.cleaned_data["mailbox"]]


class TodoCaseForm(forms.Form):
    """Hand a todo to the case worker (ADR 0104). Mailbox and recipient are the person's pick:
    a recipient offered by code, another address typed here, or none (then no mail)."""

    hint = forms.CharField(
        label=_("Dein Hinweis (optional)"),
        max_length=1000,
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": _("z. B. „Doku liegt in Outline, Amadeus kurz Bescheid geben“"),
            }
        ),
    )
    mailbox = forms.ChoiceField(label=_("Falls eine Mail nötig wird: absenden aus"), required=False)
    recipient = forms.ChoiceField(label=_("an"), required=False, widget=forms.RadioSelect)
    other = forms.EmailField(
        label=_("oder an diese Adresse"),
        required=False,
        widget=forms.EmailInput(attrs={"list": "case-addresses", "autocomplete": "email"}),
    )

    def __init__(self, *args, mailboxes=(), candidates=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.mailboxes = {str(m.pk): m for m in mailboxes}
        self.candidates = {c["address"]: c for c in candidates}
        self.fields["mailbox"].choices = [
            (str(m.pk), f"{m.address} ({m.connection.name})") for m in mailboxes
        ]
        self.fields["recipient"].choices = [("", _("keine Mail"))] + [
            (c["address"], f"{c['name']} <{c['address']}>" if c["name"] else c["address"])
            for c in candidates
        ]
        self.fields["recipient"].initial = ""

    def clean(self):
        data = super().clean()
        other = (data.get("other") or "").strip().lower()
        picked = data.get("recipient") or ""
        data["to"] = other or picked
        data["to_name"] = "" if other else self.candidates.get(picked, {}).get("name", "")
        data["mailbox"] = self.mailboxes.get(data.get("mailbox") or "")
        if data["to"] and data["mailbox"] is None:
            raise forms.ValidationError(_("Für eine Mail bitte das Postfach wählen."))
        return data


class ToolClassifyForm(forms.Form):
    """Bulk classification. Each ticked tool arrives as ``tool=<id>:<fingerprint>``."""

    classification = forms.ChoiceField(label=_("Einstufen als"), choices=())

    def __init__(self, *args, **kwargs):
        from jeeves.connections.catalogue import SUGGESTED
        from jeeves.connections.models import Tool

        super().__init__(*args, **kwargs)
        self.fields["classification"].choices = [
            (value, label)
            for value, label in Tool.Classification.choices
            if value != Tool.Classification.UNCLASSIFIED
        ] + [(SUGGESTED, _("Vorschlag übernehmen"))]

    def clean(self):
        data = super().clean()
        seen = {}
        for raw in self.data.getlist("tool"):
            pk, _sep, digest = raw.partition(":")
            if not pk.isdigit() or len(digest) != 64:
                raise forms.ValidationError(_("Ungültige Auswahl."))
            seen[int(pk)] = digest
        if not seen:
            raise forms.ValidationError(_("Kein Werkzeug ausgewählt."))
        data["tools"] = seen
        return data


KIND_LABELS = {
    "mail": _("Mail"),
    "upload": _("Datei"),
    "outline": _("Outline"),
    "github_wiki": _("Wiki"),
    "github_issue": _("GitHub-Issue"),
    "todo": _("Aufgabe"),
    "reference": _("Verweis"),
    "research": _("Web-Recherche"),
}


class SourceSearchForm(forms.Form):
    """Search over the context index (ADR 0056); kinds and labels come from the index."""

    q = forms.CharField(label=_("Suche"), required=False, max_length=500)
    art = forms.MultipleChoiceField(label=_("Art"), required=False, choices=())
    kontext = forms.MultipleChoiceField(label=_("Kontext"), required=False, choices=())
    entfernt = forms.BooleanField(label=_("Entfernte zeigen"), required=False)
    ausgeblendet = forms.BooleanField(label=_("Ausgeblendete zeigen"), required=False)

    def __init__(self, *args, kinds=(), contexts=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["art"].choices = [(k, KIND_LABELS.get(k, k)) for k in kinds]
        self.fields["kontext"].choices = [(c, c) for c in contexts]


class HintForm(forms.Form):
    hint = forms.CharField(
        label=_("Was soll drinstehen? (optional)"),
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )


class ForwardForm(HintForm):
    to = forms.EmailField(
        label=_("An"),
        widget=forms.EmailInput(attrs={"list": "source-addresses", "autocomplete": "email"}),
    )
    to_name = forms.CharField(
        label=_("Name (für die Anrede, optional)"), max_length=200, required=False
    )
    field_order = ["to", "to_name", "hint"]


class SourceMailForm(ForwardForm):
    """A mail about an upload or a document: mailbox and recipient are the person's choice."""

    mailbox = forms.ChoiceField(label=_("Absenden aus"))
    attach = forms.BooleanField(label=_("Datei anhängen"), required=False)
    field_order = ["mailbox", "to", "to_name", "hint", "attach"]

    def __init__(self, *args, mailboxes=(), with_file=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.mailboxes = {str(m.pk): m for m in mailboxes}
        self.fields["mailbox"].choices = [
            (str(m.pk), f"{m.address} ({m.connection.name})") for m in mailboxes
        ]
        if not with_file:
            del self.fields["attach"]

    def clean_mailbox(self):
        return self.mailboxes[self.cleaned_data["mailbox"]]


class StructureForm(forms.Form):
    """A hint for the structuring skill (ADR 0090)."""

    hint = forms.CharField(
        label=_("Hinweis zur Gliederung (optional)"),
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": _("z. B. Termine als Tabelle")}),
    )


class LetterForm(HintForm):
    sender = forms.ChoiceField(
        label=_("Absender"),
        choices=[
            ("privat", _("Privat")),
            ("perculasoft", _("Perculasoft e.K.")),
            ("gds", _("GDS mbH")),
        ],
    )
    field_order = ["sender", "hint"]


def _split_labels(raw: str) -> list[str]:
    return [p.strip() for p in (raw or "").replace(";", ",").split(",") if p.strip()]


class SourceContextsForm(forms.Form):
    """A source's context labels, set by the person (ADR 0099), and an optional fact."""

    contexts = forms.CharField(
        label=_("Kontext-Etiketten (mit Komma getrennt)"),
        max_length=300,
        required=False,
        widget=forms.TextInput(
            attrs={"placeholder": _("z. B. privat"), "list": "source-labels", "autocomplete": "off"}
        ),
    )
    learn = forms.BooleanField(label=_("Als Fakt merken"), required=False)
    remember = forms.CharField(
        label=_("Fakt (vor dem Speichern anpassbar)"),
        max_length=300,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def clean_contexts(self):
        return _split_labels(self.cleaned_data.get("contexts", ""))

    def clean(self):
        data = super().clean()
        if data.get("learn") and not (data.get("remember") or "").strip():
            self.add_error("remember", _("Ohne Text kann ich mir nichts merken."))
        if not data.get("learn"):
            data["remember"] = ""
        return data


class MatterForm(forms.Form):
    """A matter's title, context labels and notes (ADR 0065)."""

    title = forms.CharField(
        label=_("Titel"),
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": _("z. B. „Verrechnung Gotschall“")}),
    )
    contexts = forms.CharField(
        label=_("Kontext-Etiketten (mit Komma getrennt)"),
        max_length=300,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("z. B. privat, perculasoft")}),
    )
    notes = forms.CharField(
        label=_("Notizen"),
        max_length=8000,
        required=False,
        widget=forms.Textarea(
            attrs={
                "rows": 5,
                "placeholder": _(
                    "Was du dazu weißt und nirgends steht. Skills lesen das als neuesten Stand."
                ),
            }
        ),
    )

    def clean_contexts(self):
        return _split_labels(self.cleaned_data.get("contexts", ""))


class MatterAttachForm(forms.Form):
    """Attach a source to an open matter or to a new one."""

    matter = forms.ChoiceField(label=_("Vorgang"), required=False)
    new_title = forms.CharField(
        label=_("oder neuer Vorgang"),
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("Titel des neuen Vorgangs")}),
    )

    def __init__(self, *args, matters=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.matters = {str(m.pk): m for m in matters}
        self.fields["matter"].choices = [("", _("— Vorgang wählen —"))] + [
            (str(m.pk), m.title) for m in matters
        ]

    def clean(self):
        data = super().clean()
        chosen, title = data.get("matter"), (data.get("new_title") or "").strip()
        if not chosen and not title:
            raise forms.ValidationError(_("Wähl einen Vorgang oder gib einen neuen Titel ein."))
        data["matter"] = self.matters.get(chosen) if chosen else None
        return data


class MatterNoteForm(forms.Form):
    """A dated note on a matter: a call or something done (ADR 0147)."""

    kind = forms.ChoiceField(label=_("Art"), choices=MatterNote.Kind.choices)
    day = forms.DateField(
        label=_("Datum"), widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
    )
    at = forms.TimeField(
        label=_("Uhrzeit (optional)"),
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
    )
    text = forms.CharField(
        label=_("Was war?"),
        max_length=4000,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "placeholder": _("z. B. „Mit dem Markt telefoniert, sie melden sich bis Freitag“"),
            }
        ),
    )


class SourceDateForm(forms.Form):
    """The date a document carries, set by the person (ADR 0147). Empty: the upload day."""

    day = forms.DateField(
        label=_("Dokumentdatum (leer = Upload-Datum)"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )


class MatterReferenceForm(forms.Form):
    """A reference to something in another application (a KiGis document, an Agira item)."""

    urn = forms.CharField(
        label=_("Kennung (URN)"),
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": "kigis:beleg:R-2026-0042"}),
    )
    title = forms.CharField(label=_("Titel"), max_length=300)
    url = forms.URLField(label=_("Link (optional, https)"), max_length=500, required=False)


class _MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class _MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", _MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        files = data if isinstance(data, (list, tuple)) else [data] if data else []
        if not files and self.required:
            raise forms.ValidationError(_("Wähl mindestens eine Datei."))
        # Size and emptiness are judged per file by storage, so one bad file does not stop
        # the others.
        return [f for f in files if hasattr(f, "chunks")]


class MatterFilesForm(forms.Form):
    """One or more files uploaded right on a matter (ADR 0084)."""

    files = _MultipleFileField(label=_("Dateien"))


class MatterSkillForm(forms.Form):
    """Run a skill on a matter: which mail (for a reply), which file (for the conversation
    analysis, ADR 0103) and a hint, all optional."""

    mail = forms.ChoiceField(label=_("Auf welche Mail?"), required=False)
    file = forms.ChoiceField(label=_("Welche Datei?"), required=False)
    hint = forms.CharField(
        label=_("Was soll drinstehen? (optional)"),
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def __init__(self, *args, mails=(), files=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mail"].choices = [("", _("— neueste Mail —"))] + [
            (r["item"].urn, _mail_label(r)) for r in mails
        ]
        self.fields["file"].choices = [("", _("— neueste Datei —"))] + [
            (r["item"].urn, _file_label(r)) for r in files
        ]


class MatterMailForm(forms.Form):
    """A mail written on a matter (ADR 0108). Mailbox and recipient are the person's pick: an
    address offered by code, another one typed here, or a mail of the matter to answer."""

    reply_to = forms.ChoiceField(label=_("Art"), required=False)
    mailbox = forms.ChoiceField(label=_("Absenden aus"), required=False)
    recipient = forms.ChoiceField(label=_("An"), required=False, widget=forms.RadioSelect)
    other = forms.EmailField(
        label=_("oder an diese Adresse"),
        required=False,
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    to_name = forms.CharField(
        label=_("Name (optional)"),
        max_length=200,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("z. B. Herr Maier")}),
    )
    hint = forms.CharField(
        label=_("Was soll drinstehen?"),
        max_length=2000,
        required=False,
        widget=forms.Textarea(
            attrs={"rows": 3, "placeholder": _("z. B. „Termin bestätigen, Unterlagen bis Freitag“")}
        ),
    )

    def __init__(self, *args, mailboxes=(), candidates=(), mails=(), suggested=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.mailboxes = {str(m.pk): m for m in mailboxes}
        self.candidates = {c["address"]: c for c in candidates}
        self.fields["reply_to"].choices = [("", _("Neue Mail"))] + [
            (r["item"].urn, _("Antwort auf: %(mail)s") % {"mail": _mail_label(r)}) for r in mails
        ]
        self.fields["mailbox"].choices = [
            (str(m.pk), f"{m.address} ({m.connection.name})") for m in mailboxes
        ]
        if suggested is not None:
            self.fields["mailbox"].initial = str(suggested.pk)
        self.fields["recipient"].choices = [
            (c["address"], f"{c['name']} <{c['address']}>" if c["name"] else c["address"])
            for c in candidates
        ]

    def clean(self):
        data = super().clean()
        if data.get("reply_to"):
            data.update(mailbox=None, to="", to_name="")
            return data
        other = (data.get("other") or "").strip().lower()
        picked = data.get("recipient") or ""
        data["to"] = other or picked
        typed = " ".join((data.get("to_name") or "").split())
        data["to_name"] = typed or (
            "" if other else self.candidates.get(picked, {}).get("name", "")
        )
        data["mailbox"] = self.mailboxes.get(data.get("mailbox") or "")
        if not data["to"]:
            raise forms.ValidationError(_("Bitte einen Empfänger wählen oder eintragen."))
        if data["mailbox"] is None:
            raise forms.ValidationError(_("Bitte das Postfach wählen."))
        return data


class MatterLetterForm(forms.Form):
    """A letter written on a matter (ADR 0108): sender label, addressee and a hint."""

    sender = forms.ChoiceField(
        label=_("Absender"),
        choices=[
            ("privat", _("Privat")),
            ("perculasoft", _("Perculasoft e.K.")),
            ("gds", _("GDS mbH")),
        ],
    )
    addressee = forms.CharField(
        label=_("An wen? (optional)"),
        max_length=300,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("z. B. Hausverwaltung Müller, Landshut")}),
    )
    hint = forms.CharField(
        label=_("Was soll drinstehen?"),
        max_length=2000,
        required=False,
        widget=forms.Textarea(
            attrs={"rows": 3, "placeholder": _("z. B. „Widerspruch gegen die Nachforderung“")}
        ),
    )


def _file_label(row) -> str:
    when = f"{timezone.localtime(row['at']):%d.%m.} " if row["at"] else ""
    return f"{when}{row['info'].title}"[:120]


def _mail_label(row) -> str:
    when = f"{timezone.localtime(row['at']):%d.%m.} " if row["at"] else ""
    return f"{when}{row['info'].sender}: {row['info'].title}"[:120]


class NewMailForm(forms.Form):
    """A new mail written in the app ("Neue Mail", ADR 0077). The person picks the mailbox and
    types the one recipient; nothing is sent before the proposal is approved."""

    sender = forms.ChoiceField(label=_("Von"))
    to = forms.EmailField(
        label=_("An"),
        max_length=254,
        widget=forms.EmailInput(
            attrs={"autocomplete": "email", "inputmode": "email", "autocapitalize": "off"}
        ),
    )
    subject = forms.CharField(label=_("Betreff"), max_length=255)
    text = forms.CharField(
        label=_("Text"),
        max_length=20_000,
        widget=forms.Textarea(
            attrs={
                "rows": 10,
                "autocapitalize": "sentences",
                "placeholder": _("Ohne Signatur, die hängt Jeeves je Postfach an."),
            }
        ),
    )

    def __init__(self, *args, mailboxes=(), **kwargs):
        super().__init__(*args, **kwargs)
        choices = [(str(m.urn), m.address) for m in mailboxes]
        if len(choices) != 1:
            choices = [("", _("— Postfach wählen —"))] + choices
        self.fields["sender"].choices = choices


class PushSettingsForm(forms.Form):
    """What is pushed and the quiet hours (ADR 0082). Both times empty: no quiet hours."""

    needs = forms.BooleanField(label=_("Neu unter „Braucht dich“"), required=False)
    health = forms.BooleanField(label=_("Störungen von Jeeves selbst"), required=False)
    due = forms.BooleanField(label=_("Fällige Wiedervorlagen und Nachfassen"), required=False)
    house = forms.BooleanField(label=_("Störungen im Haus (Home Assistant)"), required=False)
    show_titles = forms.BooleanField(
        label=_("Titel fälliger Aufgaben in der Nachricht zeigen"), required=False
    )
    quiet_from = forms.TimeField(label=_("Ruhezeit von"), required=False)
    quiet_until = forms.TimeField(label=_("bis"), required=False)

    def clean(self):
        data = super().clean()
        if bool(data.get("quiet_from")) != bool(data.get("quiet_until")):
            raise forms.ValidationError(_("Für die Ruhezeit beide Uhrzeiten angeben oder keine."))
        return data


class SupportRuleForm(forms.Form):
    """A support rule (ADR 0086): product, Agira project and type picked from Agira's lists,
    the repository typed or taken from the Agira project."""

    product = forms.CharField(
        label=_("Produkt"),
        max_length=100,
        help_text=_("So, wie es am Fall steht (Jeeves' Einschätzung oder deine Eingabe)."),
    )
    issue_target = forms.ChoiceField(
        label=_("Issues gehen nach"),
        choices=[("agira", _("Agira")), ("github", _("GitHub (ins Repository unten)"))],
        initial="agira",
        required=False,
        help_text=_("Für GitHub braucht es das Repository, Agira-Projekt und -Typ entfallen."),
    )
    agira_project = forms.TypedChoiceField(
        label=_("Agira-Projekt"), coerce=int, choices=(), required=False, empty_value=None
    )
    agira_type = forms.TypedChoiceField(
        label=_("Issue-Typ"), coerce=int, choices=(), required=False, empty_value=None
    )
    github_repo = forms.CharField(
        label=_("GitHub-Repository (optional)"),
        max_length=201,
        required=False,
        widget=forms.TextInput(
            attrs={"list": "support-rule-repos", "placeholder": "owner/repo", "autocomplete": "off"}
        ),
        help_text=_(
            "Leer lassen: Jeeves nimmt das Repository, das im Agira-Projekt hinterlegt ist. "
            "Ohne Repository gibt es keine Code-Recherche."
        ),
    )
    github_ref = forms.CharField(
        label=_("Branch (optional)"),
        max_length=100,
        required=False,
        help_text=_("Leer lassen für den Standard-Branch."),
    )
    enabled = forms.BooleanField(label=_("Aktiv"), required=False, initial=True)

    def __init__(self, *args, projects=(), types=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["agira_project"].choices = [("", "—")] + [
            (p["id"], f"#{p['id']} {p['name']}" + (f" [{p['status']}]" if p["status"] else ""))
            for p in projects
        ]
        if types is None:  # the type list is not available: a number still works
            self.fields["agira_type"] = forms.IntegerField(
                label=_("Issue-Typ (Nr.)"),
                min_value=1,
                required=False,
                help_text=_(
                    "Agira liefert die Typen nicht (Werkzeug list_item_types fehlt oder ist "
                    "nicht als lesend eingestuft). Trag die Typ-Nummer ein."
                ),
            )
        else:
            self.fields["agira_type"].choices = [("", "—")] + [(t["id"], t["name"]) for t in types]


class WebResearchForm(forms.Form):
    """Start a web research (ADR 0087). Limits are checked again by the service."""

    question = forms.CharField(
        label=_("Was soll ich herausfinden?"),
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 4, "autocapitalize": "sentences"}),
    )
    guiding_questions = forms.CharField(
        label=_("Leitfragen (eine je Zeile, optional)"),
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    instructions = forms.CharField(
        label=_("Hinweise zum Bericht (optional)"),
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text=_("Zum Beispiel: kurz halten, Tabelle mit Preisen, nur deutsche Quellen."),
    )
    background = forms.CharField(
        label=_("Hintergrund (optional)"),
        required=False,
        max_length=4000,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=_(
            "Was die Recherche über dich wissen soll, z. B. „Jeeves nutzt das Python-Agent-SDK“. "
            "Hilft bei den Suchanfragen; persönliche Details lässt Jeeves aus der Suche heraus."
        ),
    )
    matter = forms.ChoiceField(
        label=_("Vorgang als Hintergrund (optional)"), required=False, choices=()
    )
    source_urns = forms.MultipleChoiceField(
        label=_("Quellen als Hintergrund"),
        required=False,
        choices=(),
        widget=forms.CheckboxSelectMultiple,
    )
    urls = forms.CharField(
        label=_("Diese Seiten auf jeden Fall lesen (eine Adresse je Zeile, optional)"),
        required=False,
        max_length=20_000,
        widget=forms.Textarea(attrs={"rows": 2, "autocapitalize": "off", "spellcheck": "false"}),
    )
    allowed_domains = forms.CharField(
        label=_("Nur diese Domains (optional)"),
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 1, "autocapitalize": "off", "spellcheck": "false"}),
    )
    blocked_domains = forms.CharField(
        label=_("Diese Domains meiden (optional)"),
        required=False,
        max_length=5000,
        widget=forms.Textarea(attrs={"rows": 1, "autocapitalize": "off", "spellcheck": "false"}),
    )
    max_rounds = forms.IntegerField(
        label=_("Höchstens Runden"),
        min_value=1,
        max_value=settings.JEEVES_WEB_ROUNDS_MAX,
        initial=4,
    )
    pages_per_round = forms.IntegerField(
        label=_("Seiten je Runde"),
        min_value=1,
        max_value=settings.JEEVES_WEB_PAGES_PER_ROUND_MAX,
        initial=settings.JEEVES_WEB_PAGES_PER_ROUND,
    )

    def __init__(self, *args, matters=(), sources=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["matter"].choices = [("", "—")] + [(str(m.pk), m.title) for m in matters]
        self.fields["source_urns"].choices = [(s.urn, s.title or s.urn) for s in sources]
        if not sources:
            del self.fields["source_urns"]


class WebResearchIssueForm(forms.Form):
    """Pick the Agira project and type for an issue from a research (ADR 0087)."""

    title = forms.CharField(label=_("Titel"), max_length=200)
    project = forms.TypedChoiceField(label=_("Agira-Projekt"), coerce=int)
    item_type = forms.TypedChoiceField(label=_("Typ"), coerce=int)

    def __init__(self, *args, projects=(), types=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["project"].choices = [("", _("— Projekt wählen —"))] + [
            (p["id"], p["name"]) for p in projects
        ]
        self.fields["item_type"].choices = [("", _("— Typ wählen —"))] + [
            (t["id"], t["name"]) for t in types
        ]


class ProfileForm(forms.ModelForm):
    """The signed-in person's own name and address; nothing that grants rights."""

    class Meta:
        model = get_user_model()
        fields = ["first_name", "last_name", "email"]
        labels = {"first_name": _("Vorname"), "last_name": _("Nachname"), "email": _("E-Mail")}


class BrandForm(forms.ModelForm):
    """One brand (Erscheinungsbild) of a context label (ADR 0089)."""

    logo = forms.FileField(
        label=_("Logo (PNG oder JPEG)"),
        required=False,
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg"}),
    )
    remove_logo = forms.BooleanField(label=_("Logo entfernen"), required=False)

    class Meta:
        model = Brand
        fields = [
            "label",
            "name",
            "primary_color",
            "secondary_color",
            "accent_color",
            "text_color",
            "light_color",
            "heading_font",
            "body_font",
            "sender",
            "footer",
            "signature",
        ]
        widgets = {
            "primary_color": forms.TextInput(attrs={"type": "color"}),
            "secondary_color": forms.TextInput(attrs={"type": "color"}),
            "accent_color": forms.TextInput(attrs={"type": "color"}),
            "text_color": forms.TextInput(attrs={"type": "color"}),
            "light_color": forms.TextInput(attrs={"type": "color"}),
            "sender": forms.Textarea(attrs={"rows": 4}),
            "footer": forms.Textarea(attrs={"rows": 4}),
        }

    def clean_label(self):
        return (self.cleaned_data.get("label") or "").strip().lower()


class CaseBriefForm(forms.Form):
    """ "Neuer Fall" (ADR 0110): what the case worker should do, files and context labels."""

    text = forms.CharField(
        label=_("Was soll der Fallbearbeiter tun?"),
        max_length=4000,
        widget=forms.Textarea(
            attrs={
                "rows": 6,
                "placeholder": _(
                    "z. B. „Prüf, ob Shapr3D ein Jahresabo nach 10 Tagen erstattet, und sag mir, "
                    "wie ich es kündige.“ Links mit https liest er mit."
                ),
            }
        ),
    )
    contexts = forms.CharField(
        label=_("Kontext-Etiketten (optional, mit Komma getrennt)"),
        max_length=300,
        required=False,
        widget=forms.TextInput(
            attrs={"placeholder": _("z. B. privat"), "list": "case-labels", "autocomplete": "off"}
        ),
    )
    files = MultipleFileField(label=_("Dateien (optional)"), required=False)

    def clean_contexts(self):
        return _split_labels(self.cleaned_data.get("contexts", ""))
