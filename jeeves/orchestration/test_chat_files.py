"""Files in the chat (ADR 0146, step 4)."""

import json
from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.context.models import MatterItem, Source
from jeeves.orchestration import chat, chat_files, jobs, matters, service
from jeeves.orchestration.models import (
    Autonomy,
    ChatChange,
    ChatConversation,
    ChatMessage,
    Event,
    Suggestion,
    Task,
)
from jeeves.orchestration.test_chat import decision
from jeeves.orchestration.test_suggestions import offering_skill
from jeeves.orchestration.test_vision import RECEIPT, VisionBase, envelope, png
from jeeves.orchestration.tests import Jobs
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload


def text_file(name="angebot.txt", data=b"Angebot ueber 4711 Euro"):
    return SimpleUploadedFile(name, data, content_type="text/plain")


def photo(name="beleg.png"):
    return SimpleUploadedFile(name, png(40, 30, mode="RGB"), content_type="image/png")


class FilesBase(VisionBase):
    def setUp(self):
        super().setUp()
        chosen = override_settings(
            JEEVES_CHAT_PROVIDER="fake",
            JEEVES_CHAT_MODEL="fake-model",
            JEEVES_EMBEDDINGS_MODEL="",
            JEEVES_CASE_AUTOSTART=False,
        )
        chosen.enable()
        self.addCleanup(chosen.disable)
        self.client.force_login(self.user)

    def send(self, text, files, conversation=None):
        with self.captureOnCommitCallbacks(execute=True):
            return chat.send(text, by_user=self.user, conversation=conversation, files=files)

    def ask(self, text, files, answers, conversation=None):
        provider = SequenceProvider(answers)
        with override_provider("fake", provider), Jobs(self) as q:
            conversation = self.send(text, files, conversation)
            q.drain()
        return conversation, conversation.messages.last(), provider


def state(request) -> dict:
    content = request.messages[0].content
    return json.loads(content.removeprefix("<chat_state>\n").removesuffix("\n</chat_state>"))


class ChatFileTests(FilesBase):
    def test_a_file_goes_the_usual_way_and_can_be_read(self):
        with Jobs(self) as q:
            conversation = self.send("Was steht da drin?", [text_file()])
            upload = Upload.objects.get()
            urn = str(upload.urn)
            provider = SequenceProvider(
                [decision("read_source", urn), decision(text="4711 Euro.", refs=[urn])]
            )
            with override_provider("fake", provider):
                q.drain()
        reply = conversation.messages.last()
        self.assertEqual((reply.status, reply.text), ("done", "4711 Euro."))
        self.assertTrue(Source.objects.filter(urn=urn).exists())
        event = Event.objects.get(type="upload.received")
        self.assertEqual(event.payload["chat"], str(conversation.urn))
        self.assertFalse(Suggestion.objects.exists())
        (asked,) = state(provider.requests[0])["conversation"]
        self.assertEqual(asked["files"], [{"urn": urn, "name": "angebot.txt", "text": "readable"}])
        self.assertIn("4711", provider.requests[1].messages[0].content)
        page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
        self.assertContains(page, reverse("web:download", args=[upload.pk]))

    def test_the_same_file_again_is_stored_once(self):
        conversation, _, _ = self.ask("Eins", [text_file()], [decision(text="ok")])
        self.ask("Zwei", [text_file(), text_file()], [decision(text="ok")], conversation)
        self.assertEqual(Upload.objects.count(), 1)
        self.assertEqual(Event.objects.filter(type="upload.received").count(), 1)
        self.assertEqual(len(conversation.messages.filter(role="person").last().refs), 1)

    def test_contract_a_file_marks_the_conversation_as_foreign(self):
        conversation, _, _ = self.ask("", [text_file()], [decision(text="Ein Angebot.")])
        conversation.refresh_from_db()
        self.assertTrue(conversation.foreign)
        self.assertEqual(conversation.title, "angebot.txt")

    def test_the_reply_waits_for_a_photo_without_a_model_call(self):
        answers = [envelope(RECEIPT), decision(text="Ein Tankbeleg.")]
        provider = SequenceProvider(answers)
        with override_provider("fake", provider), Jobs(self) as q:
            conversation = self.send("Was ist das?", [photo()])
            # The chat's own job runs first: nothing is read yet, so it only waits.
            q.queue.sort(key=lambda job: "chat_step" not in job[0] and "run_task" not in job[0])
            q.drain(limit=1)
            reply = conversation.messages.last()
            self.assertEqual(reply.pending, {"reading": [str(Upload.objects.get().urn)]})
            self.assertEqual((provider.requests, len(q.queue)), ([], 1))
            page = self.client.get(reverse("web:conversation", args=[conversation.pk]))
            self.assertContains(page, "Jeeves liest die Datei")
            q.drain()
        reply.refresh_from_db()
        self.assertEqual((reply.status, reply.text), ("done", "Ein Tankbeleg."))
        self.assertEqual(len(provider.requests), 2)
        (asked,) = state(provider.requests[1])["conversation"]
        self.assertEqual(asked["files"][0]["text"], "readable")

    def test_a_failed_reading_wakes_the_reply_too(self):
        _, reply, provider = self.ask(
            "Was ist das?", [photo()], [envelope({}, "unclear"), decision(text="Nicht lesbar.")]
        )
        self.assertEqual(reply.text, "Nicht lesbar.")
        (asked,) = state(provider.requests[1])["conversation"]
        self.assertEqual(asked["files"][0]["text"], "no readable text")

    def test_while_paused_the_reply_does_not_wait_for_the_reading(self):
        Autonomy.objects.update_or_create(pk=1, defaults={"paused": True})
        _, reply, provider = self.ask("Was ist das?", [photo()], [decision(text="Später.")])
        self.assertEqual(reply.text, "Später.")
        (asked,) = state(provider.requests[0])["conversation"]
        self.assertEqual(asked["files"][0]["text"], "not read yet")

    def test_a_reply_is_woken_only_once(self):
        with Jobs(self) as q:
            self.send("Und?", [text_file()])
            q.queue.clear()  # the index job got lost
            task = Task.objects.get(kind=Task.Kind.CHAT)
            with self.captureOnCommitCallbacks(execute=True):
                jobs.run_task(task.pk)
            self.assertEqual(q.queue, [])
            upload = Upload.objects.get()
            with self.captureOnCommitCallbacks(execute=True):
                jobs.index_upload(upload.pk)
                chat.file_read(str(upload.urn))
            self.assertEqual([j[1] for j in q.queue], [(task.pk,)])

    def test_recovery_answers_without_a_file_that_was_never_read(self):
        with Jobs(self) as q:
            conversation = self.send("Und?", [text_file()])
            q.queue.clear()
            task = Task.objects.get(kind=Task.Kind.CHAT)
            with self.captureOnCommitCallbacks(execute=True):
                jobs.run_task(task.pk)
            with self.captureOnCommitCallbacks(execute=True):
                service.recover(now=timezone.now() + timedelta(days=1))
            with override_provider("fake", SequenceProvider([decision(text="Ohne Text.")])):
                q.drain()
        self.assertEqual(conversation.messages.last().text, "Ohne Text.")

    def test_a_waiting_reply_can_be_cancelled(self):
        with Jobs(self) as q:
            conversation = self.send("Und?", [text_file()])
            task = Task.objects.get(kind=Task.Kind.CHAT)
            index = [j for j in q.queue if "index_upload" in j[0]]
            with self.captureOnCommitCallbacks(execute=True):
                jobs.run_task(task.pk)
            service.cancel(task, by_user=self.user)
            q.queue = index
            q.drain()
            self.assertEqual(q.queue, [])
        self.assertFalse(conversation.busy)

    def test_refused_files_refuse_the_whole_message(self):
        self.ask("Eins", [text_file()], [decision(text="ok")])
        Source.objects.update(status=Source.Status.REMOVED)
        cases = {
            "empty_file": [text_file("neu.txt", b"neu"), text_file("leer.txt", b"")],
            "too_large": [text_file("gross.txt", b"x" * 200)],
            "removed": [text_file()],
            "too_many_files": [text_file(f"{i}.txt", b"%d" % i) for i in range(11)],
        }
        for reason, files in cases.items():
            with (
                self.subTest(reason),
                override_settings(JEEVES_UPLOAD_MAX_BYTES=100),
                self.assertRaises(chat.ChatError) as caught,
            ):
                chat.send("Hier", by_user=self.user, files=files)
            self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(ChatConversation.objects.count(), 1)
        self.assertEqual(Upload.objects.count(), 1)

    def test_a_skill_runs_on_the_file_with_inputs_built_by_code(self):
        offering_skill(self.root / "skills", "to-kigis", "Nach KiGis", suggest_for=["upload"])
        with Jobs(self) as q:
            conversation = self.send("Leg das in KiGis ab", [text_file()])
            urn = str(Upload.objects.get().urn)
            call = json.dumps({"urn": urn, "skill": "to-kigis"})
            provider = SequenceProvider(
                [decision("start_skill", call), decision(text="Läuft.")] + [envelope({})] * 2
            )
            with override_provider("fake", provider):
                q.drain()
        change = ChatChange.objects.get()
        self.assertEqual((change.tool, change.status), ("start_skill", "done"))
        self.assertEqual(change.message.conversation, conversation)
        run = SkillRun.objects.get(skill="to-kigis")
        self.assertEqual(run.inputs["upload_urn"], urn)
        self.assertFalse(Task.objects.get(name="to-kigis").chosen)
        self.assertEqual(Proposal.objects.filter(category="A").count(), 0)

    def test_the_file_can_be_added_to_a_matter(self):
        matter = matters.create("Umbau", by_user=self.user)
        with Jobs(self) as q:
            self.send("Pack das zum Umbau", [text_file()])
            urn = str(Upload.objects.get().urn)
            call = json.dumps({"matter_urn": str(matter.urn), "item_urn": urn})
            provider = SequenceProvider(
                [
                    decision("list_matters"),
                    decision("add_to_matter", call),
                    decision(text="Erledigt."),
                ]
            )
            with override_provider("fake", provider):
                q.drain()
        self.assertTrue(MatterItem.objects.filter(matter=matter, urn=urn).exists())

    def test_contract_a_file_is_known_only_in_its_conversation(self):
        self.ask("Hier", [text_file()], [decision(text="ok")])
        other = ChatConversation.objects.create(title="x", on_behalf_of=self.user)
        self.assertNotIn(str(Upload.objects.get().urn), chat._known(other).urns)

    def test_the_audit_log_holds_no_file_name(self):
        self.ask("Hier", [text_file("Geheimwort.txt")], [decision(text="ok")])
        logged = json.dumps(list(AuditEntry.objects.values()), default=str)
        self.assertNotIn("Geheimwort", logged)

    def test_the_page_takes_files_and_names_a_refused_one(self):
        url = reverse("web:chat")
        self.assertContains(self.client.get(url), 'type="file" name="files" multiple')
        with Jobs(self):
            response = self.client.post(url, {"text": "", "files": [text_file()]})
            message = ChatMessage.objects.get(role="person")
            self.assertRedirects(
                response, reverse("web:conversation", args=[message.conversation_id])
            )
            self.assertEqual(message.refs[0]["label"], "angebot.txt")
            response = self.client.post(url, {"text": "Hallo", "files": [text_file("l", b"")]})
        self.assertContains(response, "Eine Datei ist leer.")
        self.assertContains(response, "Hallo</textarea>")

    def test_a_file_just_indexed_is_not_ready_before_vision_is_queued(self):
        upload = self.upload(png(40, 30, mode="RGB"), name="a.png", content_type="image/png")
        with mock.patch("jeeves.orchestration.vision.read_upload"), Jobs(self) as q:
            self.index(q, upload)
        self.assertFalse(chat_files.ready(str(upload.urn)))
        with override_settings(JEEVES_VISION_SKILL=""):
            self.assertTrue(chat_files.ready(str(upload.urn)))
