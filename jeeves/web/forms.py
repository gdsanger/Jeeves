from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from jeeves.skills.definition import all_skill_folders


def skill_choices():
    hidden = {settings.JEEVES_SUGGESTION_SKILL}
    return [("", _("— Vorschläge —"))] + [
        (f.name, f.name) for f in all_skill_folders() if f.name not in hidden
    ]


class UploadForm(forms.Form):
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

    def clean(self):
        data = super().clean()
        if data.get("skill") and not data.get("instruction"):
            self.add_error("instruction", _("Für einen Skill brauche ich eine Anweisung."))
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
