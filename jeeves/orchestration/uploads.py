"""Hand an uploaded file on to another upload skill (ADR 0052).

A skill offered for uploads (``suggest_for: [upload]``) may find that the file is not its case,
e.g. the expense skill reads an invoice Perculasoft issued itself. Its proposal then offers the
other upload skills, from their declarations, as "Stattdessen". Only a person's click starts
one: the open proposal is closed with a note and the chosen skill runs on the same upload, with
inputs built here from the stored upload. A model never picks the skill or the file.
"""

from __future__ import annotations

from django.db import transaction

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload

from .archive import followup_for
from .models import Task
from .service import OfferError, submit, upload_candidates, upload_inputs

UPLOAD_URN_PREFIX = "jeeves:upload:"


def upload_of(proposal: Proposal) -> Upload | None:
    """The upload an open proposal of an upload skill is about, else None."""
    if proposal.status not in Proposal.OPEN or not proposal.run_urn.startswith("jeeves:run:"):
        return None
    if proposal.skill not in {s.name for s in upload_candidates()}:
        return None
    run_id = proposal.run_urn.rsplit(":", 1)[-1]
    run = SkillRun.objects.filter(pk=run_id).first() if run_id.isdigit() else None
    urn = (run.inputs or {}).get("upload_urn") if run else None
    if not isinstance(urn, str) or not urn.startswith(UPLOAD_URN_PREFIX):
        return None
    upload_id = urn.removeprefix(UPLOAD_URN_PREFIX)
    if not upload_id.isdigit():
        return None
    return Upload.objects.filter(pk=int(upload_id), uploaded_by=proposal.on_behalf_of).first()


def alternatives(proposal: Proposal) -> list:
    """The other upload skills a person can hand the file on to; empty if there is no upload."""
    if upload_of(proposal) is None:
        return []
    return [s for s in upload_candidates() if s.name != proposal.skill]


def hand_on(proposal: Proposal, name: str, *, by_user) -> Task:
    """Close the open proposal and run the upload skill ``name`` on the same file."""
    upload = upload_of(proposal)
    skill = next((s for s in alternatives(proposal) if s.name == name), None)
    if upload is None or skill is None:
        raise OfferError("Diese Datei lässt sich so nicht weitergeben.", reason="not_offered")
    with transaction.atomic():
        if Task.objects.filter(
            kind=Task.Kind.SKILL,
            name=skill.name,
            inputs__upload_urn=str(upload.urn),
            status__in=Task.OPEN,
        ).exists():
            raise OfferError("Die Datei ist dort schon in Arbeit.", reason="already_running")
        approvals.reject(proposal, by_user=by_user, note=f"Weitergegeben: {skill.label}")
        return submit(
            Task.Kind.SKILL,
            skill.name,
            {**upload_inputs(upload), "instruction": skill.label},
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(upload.urn),
            followup=followup_for(skill.name),
        )
