"""Searching the context and acting on one source (ADR 0056)."""

from __future__ import annotations

import base64
import json
import tempfile
from unittest import mock

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections import m365
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import TARGET_ARGS, M365Tools
from jeeves.connections.models import Connection, Mailbox, MailMessage, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.context import service as context
from jeeves.context.chunking import chunk_text
from jeeves.context.models import Source
from jeeves.memory.models import Fact
from jeeves.orchestration import sources
from jeeves.orchestration.models import Event, Task, Todo
from jeeves.skills import runner
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun
from jeeves.storage.service import store

KEY = Fernet.generate_key().decode()
MAIL_TEXT = (
    "Von: noreply@dhl.de\nAn: ca@example.org\nBetreff: Ihr Einlieferungsbeleg\n\n"
    "Sendungsnummer 00340434 eingeliefert an der Packstation 131 um 18:35."
)


def envelope(result, status="ok", title="Titel"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.9, "reasoning": "", "title": title}
    )


class Graph:
    """Token, the drafts and the web link lookup; records every request."""

    def __init__(self, web_link="https://outlook.office365.com/owa/?ItemID=m1", missing=False):
        self.requests = []
        self.web_link = web_link
        self.missing = missing

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        path = request.url.path
        if request.method == "POST":
            return httpx.Response(201, json={"id": "draft-1", "webLink": "https://outlook/d"})
        if request.method == "GET" and path.endswith("/messages"):
            return httpx.Response(200, json={"value": [{"webLink": self.web_link}]})
        if request.method == "GET" and "/messages/" in path:
            if self.missing:
                return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
            return httpx.Response(200, json={"webLink": self.web_link})
        return httpx.Response(404, json={"error": {"code": "NotFound"}})

    def writes(self):
        return [r for r in self.requests if r.method == "POST" and "graph" in r.url.host]


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class Base(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        storage.enable()
        self.addCleanup(storage.disable)
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="M365 privat",
            slug="m365ca",
            kind=Connection.Kind.M365,
            config={"tenant_id": "t", "client_id": "c"},
        )
        self.conn.set_secret("s")
        self.conn.save()
        self.mailbox = Mailbox.objects.create(
            connection=self.conn,
            address="ca@example.org",
            signature="Christian",
            contexts=["privat"],
        )
        self.upload, _new = store(
            ContentFile(b"%PDF-1.4 beleg", name="beleg.pdf"), uploaded_by=self.user
        )
        self.mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="m1",
            internet_message_id="<abc@dhl.de>",
            subject="Ihr Einlieferungsbeleg",
            sender="noreply@dhl.de",
            status=MailMessage.Status.INGESTED,
            attachments=[{"urn": str(self.upload.urn), "name": "beleg.pdf"}],
        )
        self.mail_source = context.index_text(
            str(self.mail.urn),
            kind="mail",
            title=self.mail.subject,
            text=MAIL_TEXT,
            contexts=["privat"],
            metadata={"sender": self.mail.sender},
            embed=False,
        )
        self.upload_source = context.index_text(
            str(self.upload.urn),
            kind="upload",
            title="beleg.pdf",
            text="Quittung Porto",
            embed=False,
        )
        self.outline_source = context.index_text(
            "outline:document:abc",
            kind="outline",
            title="Versand",
            text="Wie ich Pakete verschicke: DHL Packstation.",
            contexts=["perculasoft"],
            metadata={"url": "https://out.example.org/doc/versand"},
            embed=False,
        )

    def graph(self, stub):
        return m365.GraphClient(self.conn, http=httpx.Client(transport=httpx.MockTransport(stub)))


class JoinTests(SimpleTestCase):
    def test_overlap_of_chunks_is_dropped(self):
        text = "\n\n".join(f"Absatz {i}. " + "Wort " * 60 + "Ende." for i in range(10))
        chunks = chunk_text(text)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(context._join(chunks), text)

    def test_chunk_without_overlap_is_kept_whole(self):
        self.assertEqual(context._join(["eins", "zwei\n\ndrei"]), "eins\n\nzwei\n\ndrei")


class IndexTests(Base):
    def test_search_groups_hits_by_source_and_filters(self):
        hits = context.search_sources("DHL Packstation")
        # Vector neighbours may follow; the keyword hits come first, one entry per source.
        self.assertEqual(
            {h.source.urn for h in hits[:2]}, {str(self.mail.urn), "outline:document:abc"}
        )
        self.assertEqual(len({h.source.urn for h in hits}), len(hits))
        only_mail = context.search_sources("DHL Packstation", kinds=["mail"])
        self.assertEqual([h.source.urn for h in only_mail], [str(self.mail.urn)])
        labelled = context.search_sources("DHL Packstation", contexts=["perculasoft"])
        self.assertEqual([h.source.urn for h in labelled], ["outline:document:abc"])
        self.assertTrue(all(h.passages for h in hits))

    def test_facets_list_kinds_and_labels(self):
        facets = context.facets()
        self.assertEqual(facets["kinds"], ["mail", "outline", "upload"])
        self.assertEqual(facets["contexts"], ["perculasoft", "privat"])

    def test_removed_source_is_a_tombstone_that_sync_does_not_refill(self):
        context.remove_from_index(str(self.mail.urn))
        source = Source.objects.get(urn=str(self.mail.urn))
        self.assertEqual(source.status, Source.Status.REMOVED)
        self.assertIsNotNone(source.removed_at)
        self.assertEqual(context.search_sources("Einlieferungsbeleg", kinds=["mail"]), [])
        self.assertEqual(context.search_sources("Packstation", kinds=["mail"]), [])
        self.assertEqual(context.text_for(str(self.mail.urn)), "")
        self.assertEqual(context.full_text(str(self.mail.urn)), "")
        context.index_text(str(self.mail.urn), kind="mail", title="x", text=MAIL_TEXT, embed=False)
        source.refresh_from_db()
        self.assertEqual(source.status, Source.Status.REMOVED)
        self.assertNotIn(source, context.sources())
        self.assertIn(source, context.sources(removed=True))
        context.restore(str(self.mail.urn))
        self.assertFalse(Source.objects.filter(urn=str(self.mail.urn)).exists())

    def test_removed_upload_is_not_indexed_again(self):
        context.remove_from_index(str(self.upload.urn))
        source = context.index_upload(self.upload)
        self.assertEqual(source.status, Source.Status.REMOVED)


class AllowListContract(SimpleTestCase):
    """Forward and reply are drafts (createForward/createReply); /reply-all stays refused, and
    /forward sends only to exactly one recipient, for an approved chat mail (ADR 0074). A new
    draft carries at most one file (ADR 0056)."""

    def allowed(self, method, path, body):
        return any(
            method == m and pattern.match(path) and check(body)
            for m, pattern, check in m365.WRITE_ALLOW_LIST
        )

    def to(self, *names):
        return [{"emailAddress": {"address": f"{n}@example.org"}} for n in names]

    def draft(self, **changes):
        body = {
            "subject": "Beleg",
            "body": {"contentType": "Text", "content": "Hallo"},
            "toRecipients": self.to("a"),
        }
        body.update(changes)
        return body

    def file(self, **changes):
        item = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": "beleg.pdf",
            "contentType": "application/pdf",
            "contentBytes": "JVBERg==",
        }
        item.update(changes)
        return item

    def test_drafts_are_allowed(self):
        path = "/users/a/messages/1/createForward"
        self.assertTrue(self.allowed("POST", path, {"comment": "", "toRecipients": self.to("a")}))
        self.assertTrue(self.allowed("POST", "/users/a/messages/1/createReply", {"comment": "x"}))
        self.assertTrue(
            self.allowed("POST", "/users/a/messages", self.draft(attachments=[self.file()]))
        )

    def test_sending_or_more_than_one_is_refused(self):
        refused = [
            (
                "POST",
                "/users/a/messages/1/forward",
                {"comment": "", "toRecipients": self.to("a", "b")},
            ),
            (
                "POST",
                "/users/a/messages/1/forward",
                {"comment": "", "toRecipients": self.to("a"), "ccRecipients": self.to("b")},
            ),
            (
                "POST",
                "/users/a/messages/1/createForward",
                {"comment": "", "toRecipients": self.to("a", "b")},
            ),
            (
                "POST",
                "/users/a/messages/1/createForward",
                {"comment": "", "toRecipients": self.to("a"), "ccRecipients": self.to("b")},
            ),
            ("POST", "/users/a/messages/1/createReplyAll", {"comment": "x"}),
            ("POST", "/users/a/messages/1/replyAll", {"comment": "x"}),
            ("POST", "/users/a/messages/1/createReply", {"comment": "x", "toRecipients": []}),
            ("POST", "/users/a/messages", self.draft(attachments=[self.file(), self.file()])),
            ("POST", "/users/a/messages", self.draft(attachments=[self.file(isInline=True)])),
            (
                "POST",
                "/users/a/messages",
                self.draft(attachments=[self.file(**{"@odata.type": "#x.itemAttachment"})]),
            ),
            ("POST", "/users/a/messages/draft-1/send", {}),
        ]
        for call in refused:
            self.assertFalse(self.allowed(*call), call)


class ToolTests(Base):
    def tools(self, stub):
        return M365Tools(self.conn, graph=self.graph(stub))

    def test_targets(self):
        self.assertEqual(TARGET_ARGS["forward_mail"], ["mail_urn", "to"])
        self.assertEqual(TARGET_ARGS["draft_mail_with_file"], ["mailbox_urn", "to"])
        self.assertEqual(TARGET_ARGS["draft_reply"], ["mail_urn"])

    def test_forward_is_a_draft_with_signature(self):
        stub = Graph()
        result = self.tools(stub).call_tool(
            "forward_mail",
            {"mail_urn": str(self.mail.urn), "to": "sarah@example.org", "comment": "Zur Info."},
        )
        self.assertFalse(result.is_error, result.texts)
        (write,) = stub.writes()
        self.assertTrue(write.url.path.endswith("/messages/m1/createForward"))
        body = json.loads(write.content)
        self.assertEqual(body["comment"], "Zur Info.<br>\n<br>\nChristian")
        self.assertEqual(body["toRecipients"], [{"emailAddress": {"address": "sarah@example.org"}}])

    def test_reply_is_a_draft_in_the_thread(self):
        stub = Graph()
        result = self.tools(stub).call_tool(
            "draft_reply", {"mail_urn": str(self.mail.urn), "text": "Danke!"}
        )
        self.assertFalse(result.is_error, result.texts)
        (write,) = stub.writes()
        self.assertTrue(write.url.path.endswith("/messages/m1/createReply"))
        self.assertEqual(json.loads(write.content), {"comment": "Danke!<br>\n<br>\nChristian"})

    def test_draft_with_one_file(self):
        stub = Graph()
        arguments = {
            "mailbox_urn": str(self.mailbox.urn),
            "to": "sarah@example.org",
            "subject": "Beleg",
            "text": "Anbei der Beleg.",
            "filename": "beleg.pdf",
            "file": base64.b64encode(b"%PDF-1.4 beleg").decode(),
        }
        result = self.tools(stub).call_tool("draft_mail_with_file", arguments)
        self.assertFalse(result.is_error, result.texts)
        (write,) = stub.writes()
        (attachment,) = json.loads(write.content)["attachments"]
        self.assertEqual(attachment["name"], "beleg.pdf")
        self.assertEqual(attachment["contentType"], "application/pdf")
        with override_settings(JEEVES_MAIL_ATTACHMENT_MAX_BYTES=3):
            too_big = self.tools(Graph()).call_tool("draft_mail_with_file", arguments)
        self.assertTrue(too_big.is_error)
        broken = self.tools(Graph()).call_tool("draft_mail_with_file", {**arguments, "file": "%%"})
        self.assertTrue(broken.is_error)

    def test_web_link_falls_back_to_the_internet_message_id(self):
        stub = Graph(missing=True, web_link="https://outlook/found")
        link = m365.web_link(self.mailbox, "m1", "<abc@dhl.de>", client=self.graph(stub))
        self.assertEqual(link, "https://outlook/found")
        lookup = stub.requests[-1]
        self.assertIn("internetMessageId eq '<abc@dhl.de>'", lookup.url.params["$filter"])


@mock.patch("jeeves.orchestration.service.async_task")
class ServiceTests(Base):
    def test_inputs_and_options_are_built_by_code(self, _async):
        self.assertEqual(
            sources.skill_inputs(self.mail_source),
            {"title": "Ihr Einlieferungsbeleg", "kind": "mail", "mail_urn": str(self.mail.urn)},
        )
        self.assertEqual(sources.skill_inputs(self.upload_source)["filename"], "beleg.pdf")
        self.assertEqual(
            sources.skill_inputs(self.outline_source)["source_urn"], "outline:document:abc"
        )
        self.assertIn("forward", sources.options(self.mail_source))
        self.assertNotIn("forward", sources.options(self.upload_source))
        self.assertEqual(sources.options(self.outline_source), ["share", "todo", "nothing"])

    def test_a_mail_offers_its_fitting_skills_with_an_optional_hint(self, _async):
        # ADR 0067: a mail's source page offers the skills declared for mails.
        self.assertIn("offers", sources.options(self.mail_source))
        with mock.patch.object(sources.service, "offer_for_mail", return_value=[]) as offer:
            sources.offer_skills(self.mail_source, instruction=" Bug melden ", by_user=self.user)
        offer.assert_called_once_with(
            str(self.mail.urn), instruction="Bug melden", by_user=self.user
        )
        with mock.patch.object(sources.service, "offer_for_upload", return_value=[]) as offer:
            sources.offer_skills(self.upload_source, by_user=self.user)
        self.assertEqual(offer.call_args.kwargs["instruction"], "")

    def test_forward_takes_the_typed_recipient_only(self, _async):
        task = sources.forward(
            self.mail_source, to=" sarah@example.org ", hint="als Nachweis", by_user=self.user
        )
        self.assertEqual((task.name, task.origin_urn), ("forward-mail", str(self.mail.urn)))
        self.assertEqual(task.inputs["to"], "sarah@example.org")
        with self.assertRaises(sources.SourceError) as caught:
            sources.forward(self.mail_source, to="sarah@example.org", by_user=self.user)
        self.assertEqual(caught.exception.reason, "running")
        with self.assertRaises(sources.SourceError) as caught:
            sources.forward(self.upload_source, to="x@example.org", by_user=self.user)
        self.assertEqual(caught.exception.reason, "not_offered")
        with self.assertRaises(sources.SourceError) as caught:
            sources.forward(self.mail_source, to="kein-at", by_user=self.user)
        self.assertEqual(caught.exception.reason, "recipient")

    def test_share_with_file_and_size_limit(self, _async):
        task = sources.mail_about(
            self.upload_source,
            purpose="share",
            mailbox=self.mailbox,
            to="steuer@example.org",
            attach=True,
            by_user=self.user,
        )
        self.assertEqual(task.name, "source-mail-with-file")
        self.assertEqual(task.inputs["upload_urn"], str(self.upload.urn))
        self.assertEqual(task.inputs["mailbox_urn"], str(self.mailbox.urn))
        with override_settings(JEEVES_MAIL_ATTACHMENT_MAX_BYTES=3):
            with self.assertRaises(sources.SourceError) as caught:
                sources.mail_about(
                    self.upload_source,
                    purpose="answer",
                    mailbox=self.mailbox,
                    to="steuer@example.org",
                    attach=True,
                    by_user=self.user,
                )
        self.assertEqual(caught.exception.reason, "too_large")
        outline = sources.mail_about(
            self.outline_source,
            purpose="share",
            mailbox=self.mailbox,
            to="kalle@example.org",
            by_user=self.user,
        )
        self.assertEqual(outline.name, "source-mail")
        self.assertEqual(outline.inputs["link"], "https://out.example.org/doc/versand")

    def test_advice_shows_only_offered_options(self, _async):
        task = sources.advise(self.mail_source, by_user=self.user)
        keys = [o["key"] for o in task.inputs["options"]]
        self.assertIn("nothing", keys)
        SkillRun.objects.create(
            skill="source-advice",
            task_urn=str(task.urn),
            status=SkillRun.Status.OK,
            on_behalf_of=self.user,
            result={
                "summary": "Ein Einlieferungsbeleg.",
                "options": [
                    {"key": "nothing", "reason": "Nachweis aufbewahren."},
                    {"key": "pay_now", "reason": "erfunden"},
                    {"key": "nothing", "reason": "doppelt"},
                    {"key": "forward", "reason": "b"},
                    {"key": "todo", "reason": "c"},
                    {"key": "letter", "reason": "d"},
                ],
            },
        )
        advice = sources.advice(self.mail_source)
        self.assertEqual([o["key"] for o in advice["options"]], ["nothing", "forward", "todo"])

    def test_remove_takes_the_attachments_and_keeps_the_original(self, _async):
        removed = sources.remove(self.mail_source, by_user=self.user)
        self.assertEqual(set(removed), {str(self.mail.urn), str(self.upload.urn)})
        self.assertEqual(Source.objects.filter(status=Source.Status.REMOVED).count(), 2)
        self.assertTrue(MailMessage.objects.filter(pk=self.mail.pk).exists())
        self.assertTrue(AuditEntry.objects.filter(action="context.source_removed").exists())
        self.assertEqual(sources.options(Source.objects.get(urn=str(self.mail.urn))), [])
        sources.restore(Source.objects.get(urn=str(self.mail.urn)), by_user=self.user)
        self.mail.refresh_from_db()
        self.assertEqual(self.mail.status, MailMessage.Status.NEW)
        self.assertFalse(Source.objects.filter(status=Source.Status.REMOVED).exists())

    def test_reanalyse_runs_the_butler_for_the_mails_event(self, _async):
        event = Event.objects.create(
            source="m365",
            external_id="<abc@dhl.de>",
            type="mail.received",
            occurred_at=timezone.now(),
            object_urn=str(self.mail.urn),
            payload={"mail_urn": str(self.mail.urn)},
        )
        self.mail.event_urn = str(event.urn)
        self.mail.save()
        task = sources.reanalyse(self.mail_source, by_user=self.user)
        self.assertEqual((task.kind, task.name), (Task.Kind.AGENT, "mail-butler"))
        self.assertEqual(task.origin, Task.Origin.USER)
        self.assertEqual(task.inputs["event"]["mail_urn"], str(self.mail.urn))
        with self.assertRaises(sources.SourceError):
            sources.reanalyse(self.mail_source, by_user=self.user)

    def test_person_labels_stay_through_a_new_intake_and_drive_the_butler(self, _async):
        done = sources.set_contexts(
            self.mail_source, ["Privat ", "privat", "Bussgeld"], by_user=self.user
        )
        self.assertEqual(done.before, ["privat"])
        self.assertEqual(done.source.contexts, ["privat", "bussgeld"])
        self.assertIsNone(done.fact)
        # The intake indexes the mail again with its mailbox's labels: the person's stay.
        again = context.index_text(
            str(self.mail.urn),
            kind="mail",
            title=self.mail.subject,
            text=MAIL_TEXT + "\nNachtrag",
            contexts=["perculasoft"],
            embed=False,
        )
        self.assertEqual(again.contexts, ["privat", "bussgeld"])
        self.assertEqual(context.person_contexts(str(self.mail.urn)), ["privat", "bussgeld"])
        self.assertIsNone(context.person_contexts(str(self.upload.urn)))
        entry = AuditEntry.objects.get(action="context.source_labels_set")
        self.assertEqual(entry.details["after"], ["privat", "bussgeld"])
        event = Event.objects.create(
            source="m365",
            external_id="<abc@dhl.de>",
            type="mail.received",
            occurred_at=timezone.now(),
            object_urn=str(self.mail.urn),
            payload={"mail_urn": str(self.mail.urn)},
        )
        self.mail.event_urn = str(event.urn)
        self.mail.save()
        task = sources.reanalyse(Source.objects.get(urn=str(self.mail.urn)), by_user=self.user)
        self.assertEqual(task.contexts, ["privat", "bussgeld"])

    def test_label_fact_is_kept_only_when_asked(self, _async):
        sentence = sources.label_fact(self.mail_source)
        self.assertIn("noreply@dhl.de", sentence)
        self.assertIn(sources.LABEL_CHOICE, sentence)
        done = sources.set_contexts(
            self.mail_source, ["perculasoft"], remember=sentence, by_user=self.user
        )
        self.assertIn("„perculasoft“", done.fact.text)
        self.assertNotIn(sources.LABEL_CHOICE, done.fact.text)
        self.assertEqual(sorted(done.fact.contexts), ["perculasoft", "privat"])
        sources.remove(Source.objects.get(urn=str(self.mail.urn)), by_user=self.user)
        with self.assertRaises(sources.SourceError):
            sources.set_contexts(
                Source.objects.get(urn=str(self.mail.urn)), ["privat"], by_user=self.user
            )

    def test_todo_names_the_source(self, _async):
        todo = sources.to_todo(self.mail_source, by_user=self.user)
        self.assertIn(str(self.mail.urn), todo.text)
        self.assertEqual(Todo.objects.count(), 1)

    def test_original(self, _async):
        self.assertEqual(sources.original(self.upload_source).upload, self.upload)
        self.assertEqual(
            sources.original(self.outline_source).url, "https://out.example.org/doc/versand"
        )
        with mock.patch.object(m365, "web_link", return_value="https://outlook/m1"):
            self.assertEqual(sources.original(self.mail_source).url, "https://outlook/m1")
        with mock.patch.object(m365, "web_link", return_value=""):
            with self.assertRaises(sources.SourceError) as caught:
                sources.original(self.mail_source)
        self.assertEqual(caught.exception.reason, "not_found")


class SkillTests(Base):
    def setUp(self):
        super().setUp()
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        for name in ("forward_mail", "draft_mail_with_file", "draft_reply", "draft_mail"):
            classify_tool(
                Tool.objects.get(connection=self.conn, name=name), "write", by_user=self.user
            )

    def run_skill(self, name, inputs, answer):
        provider = SequenceProvider([answer])
        with override_provider("anthropic", provider):
            run = runner.run_skill(name, inputs, on_behalf_of=self.user, task_urn="jeeves:task:1")
        return run, provider.requests[0].messages[0].content

    def test_targets_never_come_from_the_result(self):
        for name in ("forward-mail", "source-mail", "source-mail-with-file", "mail-reply-draft"):
            skill = load_skill(name)
            self.assertEqual(skill.category, "C", name)
            for action in skill.actions:
                for arg, source in action.arguments.items():
                    if arg in ("to", "mail_urn", "mailbox_urn", "file", "filename"):
                        self.assertNotEqual(source.source, "result", (name, arg))
        self.assertEqual(load_skill("source-letter").actions, ())
        self.assertEqual(load_skill("source-advice").actions, ())

    def test_forward_proposal_waits_and_saves_one_draft(self):
        run, message = self.run_skill(
            "forward-mail",
            {"mail_urn": str(self.mail.urn), "to": "sarah@example.org"},
            envelope({"comment": "Zur Info."}),
        )
        self.assertEqual(run.status, SkillRun.Status.OK)
        self.assertIn("<mail>", message)
        proposal = Proposal.objects.get()
        (action,) = proposal.actions
        self.assertEqual(action["tool"], "forward_mail")
        self.assertEqual(action["arguments"]["to"], "sarah@example.org")
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        stub = Graph()
        approvals.execute(proposal, client_factory=lambda c: M365Tools(c, graph=self.graph(stub)))
        (write,) = stub.writes()
        self.assertTrue(write.url.path.endswith("/createForward"))

    def test_shared_file_is_read_only_when_the_action_runs(self):
        inputs = {
            **sources.skill_inputs(self.upload_source),
            "mailbox_urn": str(self.mailbox.urn),
            "to": "steuer@example.org",
            "purpose": "share",
        }
        run, message = self.run_skill(
            "source-mail-with-file", inputs, envelope({"subject": "Beleg", "text": "Anbei."})
        )
        self.assertIn("<file", message)
        proposal = Proposal.objects.get()
        (action,) = proposal.actions
        self.assertEqual(action["arguments"]["file"], {"$file": str(self.upload.urn)})
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        stub = Graph()
        approvals.execute(proposal, client_factory=lambda c: M365Tools(c, graph=self.graph(stub)))
        (write,) = stub.writes()
        (attachment,) = json.loads(write.content)["attachments"]
        self.assertEqual(base64.b64decode(attachment["contentBytes"]), b"%PDF-1.4 beleg")

    def test_outline_source_has_its_own_section_and_search_leaves_it_out(self):
        inputs = {**sources.skill_inputs(self.outline_source), "sender": "privat"}
        run, message = self.run_skill(
            "source-letter",
            inputs,
            envelope({"recipient": "DHL", "subject": "Versand", "text": "Sehr geehrte …"}),
        )
        self.assertEqual(run.status, SkillRun.Status.OK)
        self.assertIn('<source title="Versand">', message)
        self.assertIn("Wie ich Pakete verschicke", message)
        self.assertFalse(Proposal.objects.exists())
        context_part = message.split("<context>")[-1] if "<context>" in message else ""
        self.assertNotIn('urn="outline:document:abc"', context_part)


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_search_page_finds_and_filters(self):
        page = self.client.get(reverse("web:context"), {"q": "Packstation", "art": "mail"})
        self.assertContains(page, "Ihr Einlieferungsbeleg")
        self.assertNotContains(page, ">Versand<")
        self.assertContains(page, reverse("web:source", args=[str(self.mail.urn)]))
        listing = self.client.get(reverse("web:context"), {"kontext": "perculasoft"})
        self.assertContains(listing, "Versand")
        self.assertNotContains(listing, "Ihr Einlieferungsbeleg")

    def test_source_page_shows_text_original_and_actions(self):
        page = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertContains(page, "Packstation 131")
        self.assertContains(page, "In Outlook öffnen")
        self.assertContains(page, "Weiterleiten")
        self.assertContains(
            page,
            f'href="{reverse("web:download", args=[self.upload.pk])}" target="_blank"',
        )
        self.assertEqual(
            self.client.get(reverse("web:source", args=["jeeves:mail:999"])).status_code, 404
        )

    def test_original_of_an_upload_is_the_stored_file(self):
        response = self.client.get(reverse("web:source_original", args=[str(self.upload.urn)]))
        self.assertRedirects(
            response, reverse("web:download", args=[self.upload.pk]), fetch_redirect_response=False
        )

    @mock.patch("jeeves.orchestration.service.async_task")
    def test_actions(self, _async):
        url = reverse("web:source_action", args=[str(self.mail.urn), "weiterleiten"])
        bad = self.client.post(url, {"forward-to": "kein-at"})
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post(url, {"forward-to": "sarah@example.org", "forward-hint": "Nachweis"})
        self.assertRedirects(
            ok, reverse("web:source", args=[str(self.mail.urn)]), fetch_redirect_response=False
        )
        self.assertEqual(Task.objects.get().inputs["to"], "sarah@example.org")
        self.client.post(reverse("web:source_action", args=[str(self.mail.urn), "entfernen"]))
        self.assertEqual(Source.objects.get(urn=str(self.mail.urn)).status, Source.Status.REMOVED)
        removed = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertContains(removed, "Wieder in den Kontext aufnehmen")
        self.assertNotContains(removed, "Weiterleitung vorbereiten")
        self.assertEqual(
            self.client.post(
                reverse("web:source_action", args=[str(self.mail.urn), "unbekannt"])
            ).status_code,
            404,
        )

    def test_labels_are_changed_on_the_source_page(self):
        page = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertContains(page, "Kontext-Etikett ändern")
        self.assertContains(page, '<option value="perculasoft">')
        url = reverse("web:source_action", args=[str(self.mail.urn), "etiketten"])
        bad = self.client.post(url, {"labels-contexts": "privat", "labels-learn": "on"})
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post(
            url, {"labels-contexts": "perculasoft, privat", "labels-remember": "nicht gemerkt"}
        )
        self.assertRedirects(
            ok, reverse("web:source", args=[str(self.mail.urn)]), fetch_redirect_response=False
        )
        source = Source.objects.get(urn=str(self.mail.urn))
        self.assertEqual(source.contexts, ["perculasoft", "privat"])
        self.assertIsNotNone(source.contexts_set_at)
        self.assertFalse(Fact.objects.exists())
        self.client.post(
            url,
            {
                "labels-contexts": "privat",
                "labels-learn": "on",
                "labels-remember": f"Weitergeleitete Bescheide sind {sources.LABEL_CHOICE}.",
            },
        )
        self.assertEqual(Fact.objects.get().text, "Weitergeleitete Bescheide sind „privat“.")
        page = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertContains(page, "Etiketten von dir gesetzt am")

    def test_login_required(self):
        self.client.logout()
        page = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertEqual(page.status_code, 302)
