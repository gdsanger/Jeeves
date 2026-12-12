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
