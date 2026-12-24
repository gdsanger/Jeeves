"""Archiving private uploads (ADR 0061)."""

from __future__ import annotations

import json
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from jsonschema import Draft202012Validator

from jeeves.agents.test_casework import decision, done
from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.base import ProviderError
from jeeves.ai.providers.fake import FakeProvider
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.orchestration import archive, service, unclear, uploads
from jeeves.orchestration.models import Suggestion, Task
from jeeves.orchestration.tests import Jobs
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun
from jeeves.skills.runner import CHOSEN_INSTRUCTIONS
from jeeves.storage import service as storage

SKILL = "archive"
INVOICE_SKILL = "incoming-invoice-to-kigis"
RESULT = {
    "kind": "rechnung",
    "issuer": "Labor Becker",
    "document_date": "2026-12-03",
    "amount": "48,20 €",
    "reference": "R-2026-778",
    "private": True,
}


def envelope(result, status="ok", title="Rechnung · Labor Becker · 03.12.2026"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.9, "reasoning": "", "title": title}
    )


class ArchiveSkillDefinitionTests(TestCase):
    def test_offered_for_uploads_and_writes_nothing(self):
        skill = load_skill(SKILL)
        self.assertIn("upload", skill.suggest_for)
        self.assertEqual(skill.label, "Archivieren")
        # Archiving is applied by code inside Jeeves; the skill declares no action.
        self.assertEqual(skill.actions, ())
        self.assertEqual(skill.category, "A")

    def test_result_schema_refuses_unknown_fields_and_kinds(self):
        validator = Draft202012Validator(load_skill(SKILL).result_schema)
        self.assertFalse(list(validator.iter_errors(RESULT)))
        for bad in (
            {**RESULT, "kind": "diagnose"},
            {**RESULT, "document_date": "03.12.2026"},
            {**RESULT, "title": "anything"},
        ):
            self.assertTrue(list(validator.iter_errors(bad)), bad)


class ArchiveFieldsTests(TestCase):
    def test_followup_belongs_to_the_archive_skill_only(self):
        self.assertEqual(archive.followup_for(SKILL), Task.Followup.ARCHIVE_UPLOAD)
        self.assertEqual(archive.followup_for("incoming-invoice-to-kigis"), "")

    def test_title_holds_kind_issuer_and_date_only(self):
        fields = archive.fields_of({**RESULT, "issuer": "  Labor\nBecker "})
        self.assertEqual(archive.title_of(fields), "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(
            archive.title_of({**fields, "kind": "beleg", "document_date": ""}),
            "Beleg · Labor Becker",
        )

    def test_whatever_was_read_makes_an_entry(self):
        fields = archive.fields_of({**RESULT, "kind": "x", "document_date": "2026-13-40"})
        self.assertEqual((fields["kind"], fields["document_date"]), ("sonstiges", ""))
        for nothing in (None, "kaputt", {}):
            fields = archive.fields_of(nothing)
            self.assertEqual(
                archive.title_of(fields, filename="IMG_0682.jpeg"), "Dokument · IMG_0682.jpeg"
            )


class ArchiveFixture(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        media.enable()
        self.addCleanup(media.disable)
        self.user = get_user_model().objects.create_user("christian")
        self.upload, _ = storage.store(
            ContentFile(b"Labor Becker Rechnung 48,20", name="scan_0042.txt"),
            uploaded_by=self.user,
        )
        context.index_text(
            str(self.upload.urn),
            kind="upload",
            title="scan_0042.txt",
            text="Labor Becker, Rechnung R-2026-778 an Christian Angermeier, 48,20 €",
            embed=False,
        )
        self.suggestion = Suggestion.objects.create(
            source_urn=str(self.upload.urn),
            kind=Task.Kind.SKILL,
            name=SKILL,
            label="Archivieren",
            inputs={**service.upload_inputs(self.upload), "instruction": "Archivieren"},
            on_behalf_of=self.user,
        )

    def accept_and_run(self, answer):
        with Jobs(self) as q, override_provider("anthropic", SequenceProvider([answer])):
            with self.captureOnCommitCallbacks(execute=True):
                task = service.accept_suggestion(self.suggestion, by_user=self.user)
            q.drain()
        task.refresh_from_db()
        return task


class ArchiveFlowTests(ArchiveFixture):
    def test_click_archives_the_upload_with_labels_and_fields(self):
        task = self.accept_and_run(envelope(RESULT))
        self.assertEqual(task.followup, Task.Followup.ARCHIVE_UPLOAD)
        self.assertEqual(task.status, Task.Status.DONE)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])
        stored = source.metadata["archive"]
        self.assertEqual(
            {k: stored[k] for k in RESULT if k != "private"},
            {k: v for k, v in RESULT.items() if k != "private"},
        )
        self.assertTrue(stored["run"].startswith("jeeves:run:"))
        # The text stays searchable; nothing waits for approval.
        self.assertEqual(source.chunks.count(), 1)
        self.assertFalse(Proposal.objects.exists())
        self.assertTrue(AuditEntry.objects.filter(action="context.upload_archived").exists())
        found = context.sources(contexts=["aufbewahren"])
        self.assertEqual(list(found), [source])

    def test_source_page_shows_the_archive_fields(self):
        self.accept_and_run(envelope(RESULT))
        self.client.force_login(self.user)
        response = self.client.get(reverse("web:source", args=[str(self.upload.urn)]))
        for text in ("Rechnung · Labor Becker · 03.12.2026", "aufbewahren", "48,20 €"):
            self.assertContains(response, text)

    def test_title_comes_from_code_not_from_the_model(self):
        self.accept_and_run(envelope(RESULT, title="Laborwerte Schilddrüse, Labor Becker"))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertNotIn("Schilddrüse", source.title)

    def test_audit_entry_holds_no_content(self):
        self.accept_and_run(envelope(RESULT))
        entry = AuditEntry.objects.get(action="context.upload_archived")
        self.assertNotIn("Labor Becker", json.dumps(entry.details))

    @override_settings(JEEVES_CASE_AUTOSTART=True)
    def test_unclear_result_archives_all_the_same_and_asks_nobody(self):
        task = self.accept_and_run(envelope(None, "unclear"))
        self.assertEqual(task.status, Task.Status.DONE)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Dokument · scan_0042.txt")
        self.assertEqual(source.contexts, ["aufbewahren"])
        self.assertIn("archive", source.metadata)
        self.assertFalse(Proposal.objects.exists())
        self.assertFalse(Task.objects.filter(kind=Task.Kind.AGENT).exists())

    def test_same_file_again_keeps_the_archive(self):
        self.accept_and_run(envelope(RESULT))
        context.index_upload(self.upload)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])
        self.assertEqual(source.metadata["archive"]["issuer"], "Labor Becker")

    def test_existing_labels_are_kept(self):
        Source.objects.filter(urn=str(self.upload.urn)).update(contexts=["gesundheit", "privat"])
        self.accept_and_run(envelope(RESULT))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.contexts, ["gesundheit", "privat", "aufbewahren"])

    def test_removed_source_is_not_archived(self):
        context.remove_from_index(str(self.upload.urn))
        self.accept_and_run(envelope(RESULT))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.status, Source.Status.REMOVED)
        self.assertNotIn("archive", source.metadata)

    def test_business_document_is_archived_by_the_same_skill(self):
        result = {**RESULT, "kind": "bescheid", "issuer": "Finanzamt Landshut", "private": False}
        task = self.accept_and_run(envelope(result))
        self.assertEqual(task.status, Task.Status.DONE)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Bescheid · Finanzamt Landshut · 03.12.2026")
        self.assertEqual(source.contexts, ["aufbewahren"])
        self.assertNotIn("R-2026-778", source.title)
        self.assertEqual(source.metadata["archive"]["reference"], "R-2026-778")
        self.assertFalse(Proposal.objects.exists())
        entry = AuditEntry.objects.get(action="context.upload_archived")
        self.assertNotIn("Finanzamt", json.dumps(entry.details))

    def test_private_label_set_before_is_kept(self):
        Source.objects.filter(urn=str(self.upload.urn)).update(contexts=["privat"])
        self.accept_and_run(envelope({**RESULT, "private": False}))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])

    def test_run_without_a_source_to_archive_fails_the_task(self):
        context.remove_from_index(str(self.upload.urn))
        for answer in (envelope(RESULT), envelope(None, "unclear")):
            Suggestion.objects.update(status=Suggestion.Status.OFFERED)
            task = self.accept_and_run(answer)
            self.assertEqual(task.status, Task.Status.FAILED)
            self.assertEqual(task.error_type, "archive_failed")

    def test_hand_on_from_another_upload_proposal_archives_too(self):
        task = Task.objects.create(
            kind=Task.Kind.SKILL,
            name=INVOICE_SKILL,
            inputs=service.upload_inputs(self.upload),
            on_behalf_of=self.user,
            status=Task.Status.DONE,
        )
        run = SkillRun.objects.create(
            task_urn=str(task.urn),
            skill=INVOICE_SKILL,
            status=SkillRun.Status.UNCLEAR,
            inputs=task.inputs,
            on_behalf_of=self.user,
        )
        proposal = Proposal.objects.create(
            skill=INVOICE_SKILL,
            run_urn=str(run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="Privat, nicht Perculasoft",
            on_behalf_of=self.user,
        )
        with Jobs(self) as q, override_provider("anthropic", SequenceProvider([envelope(RESULT)])):
            with self.captureOnCommitCallbacks(execute=True):
                handed = uploads.hand_on(proposal, SKILL, by_user=self.user)
            q.drain()
        self.assertEqual(handed.followup, Task.Followup.ARCHIVE_UPLOAD)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertIn("aufbewahren", source.contexts)

    def test_failed_run_archives_nothing_and_fails_the_task(self):
        with (
            Jobs(self) as q,
            override_provider(
                "anthropic", FakeProvider(error=ProviderError("weg", error_type="http_500"))
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                task = service.accept_suggestion(self.suggestion, by_user=self.user)
            q.drain()
        task.refresh_from_db()
        self.assertEqual(task.status, Task.Status.FAILED)
        self.assertNotIn("archive", Source.objects.get(urn=str(self.upload.urn)).metadata)


class ChosenSkillTests(ArchiveFixture):
    """A skill the person picks for a file is carried out, not questioned (ADR 0144)."""

    def pick(self, answer, *, skill=SKILL, index_first=True):
        """The upload form with a skill, as the dock sends it."""
        self.client.force_login(self.user)
        provider = SequenceProvider([answer])
        with Jobs(self) as q, override_provider("anthropic", provider):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(
                    reverse("web:upload"),
                    {
                        "file": SimpleUploadedFile(
                            "beleg.txt", b"Einlieferungsbeleg", "text/plain"
                        ),
                        "skill": skill,
                        "instruction": "Bitte als Retoure ablegen",
                    },
                )
            if not index_first:
                q.queue.reverse()
            q.drain()
        return Task.objects.get(name=skill), provider

    def test_skill_picked_at_the_upload_archives_the_file(self):
        task, _provider = self.pick(envelope(RESULT))
        self.assertTrue(task.chosen)
        self.assertEqual(task.followup, Task.Followup.ARCHIVE_UPLOAD)
        self.assertEqual(task.status, Task.Status.DONE)
        source = Source.objects.get(urn=task.origin_urn)
        self.assertEqual(source.title, "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])

    def test_archive_survives_an_index_job_that_comes_later(self):
        task, _provider = self.pick(envelope(RESULT), index_first=False)
        self.assertEqual(task.status, Task.Status.DONE)
        source = Source.objects.get(urn=task.origin_urn)
        self.assertEqual(source.title, "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])

    def test_text_read_meanwhile_does_not_undo_the_archive(self):
        self.accept_and_run(envelope(RESULT))
        # A reading that started before the archive writes what it knew then.
        context.index_text(
            str(self.upload.urn), kind="upload", title="scan_0042.txt", text="Neu", embed=False
        )
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])
        self.assertEqual(source.metadata["archive"]["issuer"], "Labor Becker")

    def test_model_is_told_that_the_choice_is_made(self):
        _task, provider = self.pick(envelope(RESULT))
        self.assertIn(CHOSEN_INSTRUCTIONS, provider.requests[-1].system)
        self.assertIn("Bitte als Retoure ablegen", provider.requests[-1].messages[0].content)

    def test_clicked_suggestion_and_stattdessen_are_choices_too(self):
        self.pick(envelope(None, "unclear"), skill=INVOICE_SKILL)
        with Jobs(self):
            other = uploads.hand_on(Proposal.objects.get(), SKILL, by_user=self.user)
            clicked = service.accept_suggestion(self.suggestion, by_user=self.user)
        self.assertTrue(other.chosen)
        self.assertTrue(clicked.chosen)
        self.assertEqual(other.followup, Task.Followup.ARCHIVE_UPLOAD)

    @override_settings(JEEVES_CASE_AUTOSTART=True)
    def test_unclear_choice_goes_to_the_person_not_to_the_case_worker(self):
        task, _provider = self.pick(envelope(None, "unclear"), skill=INVOICE_SKILL)
        self.assertEqual(task.result_status, "unclear")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.UNCLEAR)
        self.assertFalse(Task.objects.filter(kind=Task.Kind.AGENT).exists())

    def test_retry_keeps_the_choice(self):
        self.pick(envelope(None, "unclear"), skill=INVOICE_SKILL)
        with Jobs(self):
            again = unclear.retry(Proposal.objects.get(), hint="Retoure", by_user=self.user)
        self.assertTrue(again.chosen)

    def test_task_nobody_picked_is_still_judged(self):
        provider = SequenceProvider([envelope(None, "unclear")])
        with Jobs(self) as q, override_provider("anthropic", provider):
            task = q.submit(
                Task.Kind.SKILL,
                INVOICE_SKILL,
                service.upload_inputs(self.upload),
                on_behalf_of=self.user,
                origin=Task.Origin.EVENT,
            )
            q.drain()
        self.assertFalse(task.chosen)
        self.assertNotIn(CHOSEN_INSTRUCTIONS, provider.requests[-1].system)


class CaseWorkerArchiveTests(ArchiveFixture):
    """An archive step of the case worker archives the file, applied by code."""

    def work(self, upload_urn=None):
        inputs = {**service.upload_inputs(self.upload)}
        if upload_urn:
            inputs["upload_urn"] = upload_urn
        archive_step = decision("run_skill", skill=SKILL, inputs_json=json.dumps(inputs))
        provider = SequenceProvider([archive_step, envelope(RESULT), done()])
        with Jobs(self) as q, override_provider("anthropic", provider):
            task = q.submit(
                Task.Kind.AGENT,
                "case-worker",
                {
                    "subject_urn": str(self.upload.urn),
                    "proposal_urn": "jeeves:proposal:999999",
                    **service.upload_inputs(self.upload),
                    "trigger": {"name": "x", "title": "x", "summary": "", "reasoning": ""},
                },
                on_behalf_of=self.user,
                origin=Task.Origin.USER,
            )
            q.drain()
        task.refresh_from_db()
        return task, service.agent_run_of(task)

    def test_step_archives_the_file_of_the_case(self):
        task, run = self.work()
        self.assertEqual((run.steps[0]["status"], run.steps[0]["archived"]), ("ok", True))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])
        # Once per step, whatever job comes next.
        self.assertEqual(archive.apply_steps(task, run), 0)
        self.assertEqual(AuditEntry.objects.filter(action="context.upload_archived").count(), 1)

    def test_file_the_case_does_not_name_is_refused(self):
        other, _ = storage.store(ContentFile(b"Fremd", name="fremd.txt"), uploaded_by=self.user)
        context.index_text(
            str(other.urn), kind="upload", title="fremd.txt", text="Fremd", embed=False
        )
        _task, run = self.work(upload_urn=str(other.urn))
        self.assertEqual(run.steps[0]["error_type"], "archive_failed")
        self.assertEqual(run.steps[0]["status"], "error")
        self.assertNotIn("archive", Source.objects.get(urn=str(other.urn)).metadata)

    def test_removed_file_makes_the_step_an_error(self):
        context.remove_from_index(str(self.upload.urn))
        _task, run = self.work()
        self.assertEqual(run.steps[0]["error_type"], "archive_failed")
