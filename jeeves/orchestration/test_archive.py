"""Archiving private uploads (ADR 0061)."""

from __future__ import annotations

import json
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from jsonschema import Draft202012Validator

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.orchestration import archive, service, uploads
from jeeves.orchestration.models import Suggestion, Task
from jeeves.orchestration.tests import Jobs
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun
from jeeves.storage import service as storage

SKILL = "archive-private"
RESULT = {
    "kind": "rechnung",
    "issuer": "Labor Becker",
    "document_date": "2026-12-03",
    "amount": "48,20 €",
    "reference": "R-2026-778",
}


def envelope(result, status="ok", title="Private Rechnung · Labor Becker · 03.12.2026"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.9, "reasoning": "", "title": title}
    )


class ArchiveSkillDefinitionTests(TestCase):
    def test_offered_for_uploads_and_writes_nothing(self):
        skill = load_skill(SKILL)
        self.assertIn("upload", skill.suggest_for)
        self.assertEqual(skill.label, "Privat archivieren")
        # Archiving is applied by code inside Jeeves; the skill declares no action.
        self.assertEqual(skill.actions, ())
        self.assertEqual(skill.category, "A")

    def test_result_schema_refuses_unknown_fields_and_kinds(self):
        validator = Draft202012Validator(load_skill(SKILL).result_schema)
        self.assertFalse(list(validator.iter_errors(RESULT)))
        for bad in (
            {**RESULT, "kind": "diagnose"},
            {**RESULT, "issuer": ""},
            {**RESULT, "document_date": "03.12.2026"},
            {**RESULT, "title": "anything"},
        ):
            self.assertTrue(list(validator.iter_errors(bad)), bad)


class ArchiveTitleTests(TestCase):
    def test_title_holds_kind_issuer_and_date_only(self):
        fields = archive.fields_of({**RESULT, "issuer": "  Labor\nBecker "})
        self.assertEqual(archive.title_of(fields), "Private Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(
            archive.title_of({**fields, "kind": "beleg", "document_date": ""}),
            "Privater Beleg · Labor Becker",
        )

    def test_unknown_kind_and_bad_date_are_cleaned(self):
        fields = archive.fields_of({**RESULT, "kind": "x", "document_date": "2026-13-40"})
        self.assertEqual((fields["kind"], fields["document_date"]), ("sonstiges", ""))
        self.assertIsNone(archive.fields_of({**RESULT, "issuer": ""}))
        self.assertIsNone(archive.fields_of("kaputt"))


class ArchiveFlowTests(TestCase):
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
            label="Privat archivieren",
            inputs={**service.upload_inputs(self.upload), "instruction": "Privat archivieren"},
            on_behalf_of=self.user,
        )

    def accept_and_run(self, answer):
        with Jobs(self) as q, override_provider("anthropic", SequenceProvider([answer])):
            with self.captureOnCommitCallbacks(execute=True):
                task = service.accept_suggestion(self.suggestion, by_user=self.user)
            q.drain()
        task.refresh_from_db()
        return task

    def test_click_archives_the_upload_with_labels_and_fields(self):
        task = self.accept_and_run(envelope(RESULT))
        self.assertEqual(task.followup, Task.Followup.ARCHIVE_UPLOAD)
        self.assertEqual(task.status, Task.Status.DONE)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Private Rechnung · Labor Becker · 03.12.2026")
        self.assertEqual(source.contexts, ["privat", "aufbewahren"])
        stored = source.metadata["archive"]
        self.assertEqual({k: stored[k] for k in RESULT}, RESULT)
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
        for text in ("Private Rechnung · Labor Becker · 03.12.2026", "aufbewahren", "48,20 €"):
            self.assertContains(response, text)

    def test_title_comes_from_code_not_from_the_model(self):
        self.accept_and_run(envelope(RESULT, title="Laborwerte Schilddrüse, Labor Becker"))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertNotIn("Schilddrüse", source.title)

    def test_audit_entry_holds_no_content(self):
        self.accept_and_run(envelope(RESULT))
        entry = AuditEntry.objects.get(action="context.upload_archived")
        self.assertNotIn("Labor Becker", json.dumps(entry.details))

    def test_unclear_result_archives_nothing_and_offers_the_others(self):
        self.accept_and_run(envelope({}, "unclear"))
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual((source.title, source.contexts), ("scan_0042.txt", []))
        self.assertNotIn("archive", source.metadata)
        proposal = Proposal.objects.get()
        self.assertEqual(proposal.status, Proposal.Status.UNCLEAR)
        self.assertNotIn(SKILL, [s.name for s in uploads.alternatives(proposal)])
        self.assertEqual(uploads.upload_of(proposal), self.upload)

    def test_same_file_again_keeps_the_archive(self):
        self.accept_and_run(envelope(RESULT))
        context.index_upload(self.upload)
        source = Source.objects.get(urn=str(self.upload.urn))
        self.assertEqual(source.title, "Private Rechnung · Labor Becker · 03.12.2026")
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

    def test_hand_on_from_another_upload_proposal_archives_too(self):
        task = Task.objects.create(
            kind=Task.Kind.SKILL,
            name="incoming-invoice-to-kigis",
            inputs=service.upload_inputs(self.upload),
            on_behalf_of=self.user,
            status=Task.Status.DONE,
        )
        run = SkillRun.objects.create(
            task_urn=str(task.urn),
            skill="incoming-invoice-to-kigis",
            status=SkillRun.Status.UNCLEAR,
            inputs=task.inputs,
            on_behalf_of=self.user,
        )
        proposal = Proposal.objects.create(
            skill="incoming-invoice-to-kigis",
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
