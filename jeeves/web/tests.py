import re
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from jeeves.ai import budget
from jeeves.ai.models import AiCall
from jeeves.approvals import service
from jeeves.approvals.models import Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.context.models import Source
from jeeves.orchestration.models import Autonomy, Event, Suggestion, Task
from jeeves.storage.models import Upload

ACTION = {"name": "a", "connection": "agira", "tool": "t", "arguments": {"x": 1}, "target_args": []}


class FakeClient:
    def call_tool(self, name, arguments):
        return ToolResult(is_error=False)


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class WebTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": self.tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            },
            JEEVES_SKILLS_DIR=self.tmp.name + "/skills",
        )
        self.media.enable()
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.other = get_user_model().objects.create_user("fremd", password="pw")
        self.client.force_login(self.user)

    def tearDown(self):
        self.media.disable()
        self.tmp.cleanup()

    def proposal(self, user=None, **kw):
        return service.create(
            skill="triage",
            run_urn="jeeves:run:1",
            category="C",
            title="Issue anlegen",
            actions=[ACTION],
            on_behalf_of=user or self.user,
            **kw,
        )

    def test_login_required(self):
        self.client.logout()
        for name in ("web:home", "web:inbox", "web:studio"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response["Location"])

    def test_login_page_renders(self):
        self.client.logout()
        self.assertContains(self.client.get(reverse("login")), "Anmelden")

    def test_home_and_inbox_show_open_proposals(self):
        p = self.proposal()
        self.assertContains(self.client.get(reverse("web:home")), "Issue anlegen")
        self.assertContains(self.client.get(reverse("web:inbox")), p.title)

    def test_foreign_proposal_is_404(self):
        p = self.proposal(user=self.other)
        self.assertEqual(self.client.get(reverse("web:proposal", args=[p.pk])).status_code, 404)

    def test_approve_with_fingerprint_executes(self):
        conn = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(conn, [ToolSpec("t")], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "write", by_user=self.user)
        p = self.proposal()
        detail = self.client.get(reverse("web:proposal", args=[p.pk]))
        self.assertContains(detail, p.fingerprint)
        with mock.patch(
            "jeeves.connections.tools.McpClient.for_connection", return_value=FakeClient()
        ):
            self.client.post(
                reverse("web:proposal_approve", args=[p.pk]), {"fingerprint": p.fingerprint}
            )
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.EXECUTED)

    def test_approve_with_old_fingerprint_does_nothing(self):
        p = self.proposal()
        response = self.client.post(
            reverse("web:proposal_approve", args=[p.pk]), {"fingerprint": "alt"}, follow=True
        )
        self.assertContains(response, "geändert")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_approve_needs_post(self):
        p = self.proposal()
        self.assertEqual(
            self.client.get(reverse("web:proposal_approve", args=[p.pk])).status_code, 405
        )

    def test_correct_and_reject(self):
        p = self.proposal()
        self.client.post(
            reverse("web:proposal_correct", args=[p.pk]),
            {"action_index": 0, "arguments": '{"x": 5}'},
        )
        p.refresh_from_db()
        self.assertEqual(p.actions[0]["arguments"], {"x": 5})
        response = self.client.post(
            reverse("web:proposal_correct", args=[p.pk]),
            {"action_index": 0, "arguments": "kaputt"},
            follow=True,
        )
        self.assertContains(response, "kein gültiges JSON")
        self.client.post(reverse("web:proposal_reject", args=[p.pk]))
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.REJECTED)

    def test_unclear_proposal_offers_done_and_discard(self):
        p = self.proposal(unclear=True)
        response = self.client.get(reverse("web:proposal", args=[p.pk]))
        self.assertContains(response, reverse("web:proposal_reject", args=[p.pk]))
        self.assertContains(response, reverse("web:proposal_discard", args=[p.pk]))
        self.assertContains(response, "Verwerfen: nichts zu tun")
        self.assertNotContains(response, "Ablehnen")
        response = self.client.post(
            reverse("web:proposal_discard", args=[p.pk]), {"note": "Newsletter"}, follow=True
        )
        self.assertContains(response, "Verworfen: nichts zu tun.")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.REJECTED)

    def test_expiry_reads_as_approval_deadline_and_goes_once_closed(self):
        # The old "läuft ab <date>" was read as the expiry of the document itself.
        p = self.proposal()
        response = self.client.get(reverse("web:proposal", args=[p.pk]))
        self.assertContains(response, "Freigabe möglich bis")
        self.assertNotContains(response, "läuft ab")
        p.status = Proposal.Status.DISMISSED
        p.save()
        response = self.client.get(reverse("web:proposal", args=[p.pk]))
        self.assertNotContains(response, "Freigabe möglich bis")
        self.assertNotContains(response, "Vorschlag offen bis")
        self.assertNotContains(response, "läuft ab")

    def test_unclear_proposal_done(self):
        p = self.proposal(unclear=True)
        response = self.client.post(reverse("web:proposal_reject", args=[p.pk]), follow=True)
        self.assertContains(response, "Erledigt.")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.DISMISSED)
        # Gone from "Braucht dich"; it is listed under "Heute erledigt" instead (ADR 0122).
        home = self.client.get(reverse("web:home"))
        self.assertEqual(home.context["decisions"]["count"], 0)
        self.assertNotContains(self.client.get(reverse("web:live_needs")), p.title)
        self.assertContains(self.client.get(reverse("web:live_done")), p.title)

    def test_discard_of_a_pending_proposal_is_refused(self):
        p = self.proposal()
        response = self.client.post(reverse("web:proposal_discard", args=[p.pk]), follow=True)
        self.assertContains(response, "Nur ein unklarer Vorschlag")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_studio_shows_raw_skill_files(self):
        folder = Path(self.tmp.name) / "skills" / "kaputt"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: kaputt\n---\n")
        response = self.client.get(reverse("web:studio"))
        self.assertContains(response, "kaputt")
        self.assertContains(response, "jeeves.yaml is missing")

    def test_upload_is_stored_once_and_downloadable_by_owner_only(self):
        def post():
            f = SimpleUploadedFile("rechnung.pdf", b"%PDF-1.4 test", "application/pdf")
            return self.client.post(reverse("web:upload"), {"file": f}, follow=True)

        self.assertContains(post(), "Datei abgelegt")
        self.assertContains(post(), "schon da")
        upload = Upload.objects.get()
        self.assertEqual(upload.original_name, "rechnung.pdf")
        self.assertNotIn("rechnung", upload.file.name)
        response = self.client.get(reverse("web:download", args=[upload.pk]))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4 test")
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.get(reverse("web:download", args=[upload.pk])).status_code, 404
        )

    def test_pdf_opens_inline_other_files_download(self):
        def store(name, content_type):
            f = SimpleUploadedFile(name, name.encode(), content_type)
            self.client.post(reverse("web:upload"), {"file": f})
            return Upload.objects.get(original_name=name)

        # Mail attachments often arrive as octet-stream: the name decides then.
        pdf = store("scan.PDF", "application/octet-stream")
        text = store("notiz.txt", "text/plain")
        response = self.client.get(reverse("web:download", args=[pdf.pk]))
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        response = self.client.get(reverse("web:download", args=[text.pk]))
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_upload_with_skill_queues_a_run(self):
        folder = Path(self.tmp.name) / "skills" / "ablage"
        folder.mkdir(parents=True)
        f = SimpleUploadedFile("brief.txt", b"Hallo", "text/plain")
        with (
            mock.patch("jeeves.orchestration.service.async_task") as job,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                reverse("web:upload"),
                {"file": f, "instruction": "Bitte ablegen", "skill": "ablage"},
                follow=True,
            )
        self.assertContains(response, "läuft")
        task = Task.objects.get()
        self.assertEqual((task.kind, task.name, task.origin), ("skill", "ablage", "user"))
        self.assertEqual(task.inputs["instruction"], "Bitte ablegen")
        args, kwargs = job.call_args
        self.assertEqual(args, ("jeeves.orchestration.jobs.run_task", task.pk))
        self.assertIn("timeout", kwargs)
        self.assertTrue(Event.objects.filter(type="upload.received").exists())

    def test_skill_without_instruction_runs_with_its_label(self):
        # ADR 0067: a chosen skill needs no words; its label stands in for them.
        (Path(self.tmp.name) / "skills" / "ablage").mkdir(parents=True)
        f = SimpleUploadedFile("brief.txt", b"Hallo", "text/plain")
        with mock.patch("jeeves.web.views._skill_label", return_value="Ablegen"):
            self.client.post(reverse("web:upload"), {"file": f, "skill": "ablage"})
        task = Task.objects.get(name="ablage")
        self.assertEqual(task.inputs["instruction"], "Ablegen")
        self.assertTrue(Upload.objects.exists())

    def test_instruction_without_skill_guides_the_offers(self):
        f = SimpleUploadedFile("brief.txt", b"Hallo", "text/plain")
        with mock.patch("jeeves.orchestration.service.offer_for_upload", return_value=[]) as offer:
            self.client.post(reverse("web:upload"), {"file": f, "instruction": "archivieren"})
        self.assertEqual(offer.call_args.kwargs["instruction"], "archivieren")

    @override_settings(JEEVES_UPLOAD_MAX_BYTES=3)
    def test_too_large_upload_is_refused(self):
        f = SimpleUploadedFile("gross.txt", b"12345", "text/plain")
        response = self.client.post(reverse("web:upload"), {"file": f}, follow=True)
        self.assertContains(response, "zu groß")
        self.assertFalse(Upload.objects.exists())

    def test_control_room_shows_why_the_ai_refused_a_failed_task(self):
        from jeeves.ai.models import AiCall

        urn = "jeeves:skill-run:42"
        Task.objects.create(
            kind="skill",
            name="sentry-to-agira",
            origin="user",
            status="failed",
            error_type="http_400",
            run_urn=urn,
            on_behalf_of=self.user,
        )
        AiCall.objects.create(
            provider="anthropic",
            model="m",
            requested_model="m",
            kind="complete",
            status="error",
            run_urn=urn,
            error_type="http_400",
            error_detail="invalid_request_error: <schema> too complex",
        )
        response = self.client.get(reverse("web:control_room"))
        self.assertContains(response, "invalid_request_error: &lt;schema&gt; too complex")

    def test_control_room_lists_tasks_and_toggles_the_emergency_stop(self):
        task = Task.objects.create(
            kind="skill", name="ablage", origin="user", status="queued", on_behalf_of=self.user
        )
        response = self.client.get(reverse("web:control_room"))
        self.assertContains(response, "ablage")
        self.assertContains(response, "Not-Aus")
        self.client.post(reverse("web:autonomy_toggle"), {"paused": "1"})
        self.assertTrue(Autonomy.current().paused)
        with mock.patch("jeeves.orchestration.service.async_task"):
            self.client.post(reverse("web:autonomy_toggle"), {"paused": "0"})
        self.assertFalse(Autonomy.current().paused)
        self.client.post(reverse("web:task_cancel", args=[task.pk]))
        task.refresh_from_db()
        self.assertEqual(task.status, "cancelled")

    def test_foreign_task_cannot_be_cancelled(self):
        task = Task.objects.create(
            kind="skill", name="x", origin="user", status="queued", on_behalf_of=self.other
        )
        response = self.client.post(reverse("web:task_cancel", args=[task.pk]))
        self.assertEqual(response.status_code, 404)

    def offering_skill(self, name, label, **extra):
        folder = Path(self.tmp.name) / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {label}\n---\nTu es.\n")
        meta = {
            "category": "C",
            "model": {"provider": "fake", "model": "m"},
            "input_schema": {"type": "object"},
            "result_schema": {"type": "object"},
            "label": label,
            **extra,
        }
        import yaml

        (folder / "jeeves.yaml").write_text(yaml.safe_dump(meta))

    def test_dashboard_shows_core_state_and_systems(self):
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, "Zu Diensten")
        self.assertContains(response, "Not-Aus")
        # Details moved to the control room (ADR 0122).
        self.assertContains(self.client.get(reverse("web:control_room")), "KI (Claude)")
        self.proposal()
        self.assertContains(self.client.get(reverse("web:live_core")), "Braucht dich")
        self.client.post(reverse("web:autonomy_toggle"), {"paused": "1", "next": "home"})
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, "Angehalten")
        self.assertContains(response, "Fortsetzen")
        self.assertContains(self.client.get(reverse("web:live_running")), "Gerade läuft nichts")

    def test_dashboard_middle_column_stacks_core_autonomy_and_quick_actions(self):
        # Layout (ADR 0122, amended): "Zu Diensten", Autonomiegrad and Schnellaktionen stand one
        # below the other at the top of the middle column.
        html = self.client.get(reverse("web:home")).content.decode()
        columns = html.split('<section class="col">')[1:]
        self.assertEqual(len(columns), 3)
        middle = columns[1]
        positions = [middle.find(f'id="{card}"') for card in ("core", "autonomy", "quick")]
        self.assertTrue(all(p >= 0 for p in positions), positions)
        self.assertEqual(positions, sorted(positions))
        self.assertLess(positions[2], middle.find('data-fold="done"'))
        for other in (columns[0], columns[2]):
            for card in ("core", "autonomy", "quick"):
                self.assertNotIn(f'id="{card}"', other)

    @override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="50", JEEVES_HEALTH_BUDGET_WARN_PERCENT=90)
    def test_dashboard_shows_ai_costs_against_the_monthly_budget(self):
        month, day = budget.periods()
        call = {"skill": "s", "provider": "fake", "model": "m", "period_month": month}
        AiCall.objects.create(**call, period_day=day, cost_eur=Decimal("12.50"))
        # Another month never counts.
        old = (month - timedelta(days=1)).replace(day=1)
        AiCall.objects.create(
            **{**call, "period_month": old}, period_day=old, cost_eur=Decimal("99")
        )
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, 'id="costs"', count=1)
        for response in (home, self.client.get(reverse("web:live_costs"))):
            self.assertContains(response, "12,50 €")
            self.assertContains(response, "Budget 50 €")
            self.assertContains(response, "25 % verbraucht, noch 37,50 € frei")
            self.assertNotContains(response, "bar over")
        AiCall.objects.create(**call, period_day=day, cost_eur=Decimal("40"))
        response = self.client.get(reverse("web:live_costs"))
        self.assertContains(response, "bar over")
        self.assertContains(response, "width:100%")
        self.assertContains(response, "105 % verbraucht, noch 0,00 € frei")

    def test_upload_without_instruction_offers_suggestions(self):
        self.offering_skill("beleg", "Als Eingangsbeleg nach KiGis", suggest_for=["upload"])
        f = SimpleUploadedFile("rechnung.pdf", b"%PDF-1.4", "application/pdf")
        with override_settings(JEEVES_SUGGESTION_SKILL=""):
            response = self.client.post(reverse("web:upload"), {"file": f}, follow=True)
        # Not read yet (ADR 0094): the dock says it is looking and polls, no fixed list.
        self.assertContains(response, "Ich sehe mir „rechnung.pdf“ an")
        self.assertContains(response, reverse("web:live_assist"))
        self.assertNotContains(response, "VORSCHLAG 1")
        suggestion = Suggestion.objects.get()
        Source.objects.create(urn=suggestion.source_urn, kind="upload", status="indexed")
        response = self.client.get(reverse("web:live_assist"))
        self.assertContains(response, "VORSCHLAG 1")
        self.assertContains(response, "Nur ablegen")
        self.assertNotContains(response, "hx-trigger")
        with mock.patch("jeeves.orchestration.service.async_task"):
            response = self.client.post(
                reverse("web:suggestion_accept", args=[suggestion.pk]), follow=True
            )
        self.assertContains(response, "Sehr wohl")
        self.assertEqual(Task.objects.get().name, "beleg")
        response = self.client.post(
            reverse("web:suggestion_accept", args=[suggestion.pk]), follow=True
        )
        self.assertContains(response, "nicht mehr zur Auswahl")

    def test_foreign_suggestion_is_404(self):
        s = Suggestion.objects.create(
            source_urn="jeeves:upload:1",
            kind="skill",
            name="x",
            label="x",
            on_behalf_of=self.other,
        )
        self.assertEqual(
            self.client.post(reverse("web:suggestion_accept", args=[s.pk])).status_code, 404
        )
        self.assertEqual(
            self.client.post(reverse("web:suggestions_dismiss", args=[s.pk])).status_code, 404
        )

    def test_quick_action_button_starts_a_task(self):
        self.offering_skill("briefing", "Tages-Briefing", quick_action=True)
        self.assertContains(self.client.get(reverse("web:home")), "Tages-Briefing")
        with mock.patch("jeeves.orchestration.service.async_task"):
            self.client.post(reverse("web:quick_action"), {"kind": "skill", "name": "briefing"})
        self.assertEqual(Task.objects.get().name, "briefing")
        response = self.client.post(
            reverse("web:quick_action"), {"kind": "skill", "name": "nope"}, follow=True
        )
        self.assertContains(response, "gibt es nicht")

    def test_quick_actions_tile_has_shortcuts_without_any_skill(self):
        response = self.client.get(reverse("web:home"))
        for target in (
            reverse("web:mail_new"),
            reverse("web:matters") + "#neuer-vorgang",
            reverse("web:studio") + "#skill-erstellen",
            'action="' + reverse("web:context") + '"',
            'for="id_file"',
        ):
            self.assertContains(response, target)


class ContextPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")

    def test_requires_login(self):
        response = self.client.get("/kontext/")
        self.assertEqual(response.status_code, 302)

    def test_search_shows_hits_from_the_context_service(self):
        from jeeves.context import service as context

        context.index_text(
            urn="outline:document:1",
            kind="outline",
            title="Mietvertrag",
            text="Kaution drei Monate.",
        )
        self.client.force_login(self.user)
        response = self.client.get("/kontext/", {"q": "Kaution"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mietvertrag")
        # Relevance per hit (ADR 0064): keywords only, the word stands literally in the text.
        self.assertContains(response, "90 %")
        self.assertContains(response, "wörtlich")

    def test_weak_hits_are_folded_away(self):
        from jeeves.context import service as context

        weak = context.SourceHit(
            source=context.Source(urn="outline:document:2", kind="outline", title="Datenmodell"),
            passages=["## Kernobjekte"],
            score=0.01,
            relevance=12,
            match=context.Match.SIMILAR,
            similarity=0.4,
        )
        self.client.force_login(self.user)
        with mock.patch.object(context, "search_sources", return_value=[weak]):
            response = self.client.get("/kontext/", {"q": "RE0061"})
        self.assertContains(response, "Kein deutlicher Treffer.")
        self.assertContains(response, "1 schwacher Treffer (unter 40 %)")
        self.assertContains(response, "12 %")
        self.assertContains(response, "ähnlich")


class MemoryPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)

    def test_add_confirm_and_retire(self):
        from jeeves.memory import service as memory
        from jeeves.memory.models import Fact

        response = self.client.post(
            "/gedaechtnis/neu/", {"text": "Steuerberater ist Frau X.", "contexts": "Privat, "}
        )
        self.assertRedirects(response, "/gedaechtnis/")
        fact = Fact.objects.get()
        self.assertEqual((fact.status, fact.contexts), (Fact.Status.CONFIRMED, ["privat"]))
        [proposed] = memory.propose_facts(
            ["Mag kurze Titel."], run_urn="jeeves:run:1", on_behalf_of=self.user
        )
        self.assertContains(self.client.get("/gedaechtnis/"), "Mag kurze Titel.")
        self.client.post(f"/gedaechtnis/{proposed.pk}/confirm/")
        self.client.post(f"/gedaechtnis/{fact.pk}/retire/")
        proposed.refresh_from_db()
        fact.refresh_from_db()
        self.assertEqual(proposed.status, Fact.Status.CONFIRMED)
        self.assertEqual(fact.status, Fact.Status.RETIRED)

    def test_similar_facts_are_pointed_out_and_nothing_is_deleted(self):
        from jeeves.memory import service as memory
        from jeeves.memory.models import Fact

        memory.add_fact("Kalle ist Karl Ebner und hat ebner@gdsinfo.de", by_user=self.user)
        memory.add_fact(
            "Kalle = Karl Ebner (ebner@gdsinfo.de), nutzt TCC mit NinjaTrader 8.", by_user=self.user
        )
        response = self.client.get("/gedaechtnis/")
        self.assertContains(response, "Ähnlich wie:", count=2)
        self.assertEqual(Fact.objects.filter(status=Fact.Status.CONFIRMED).count(), 2)

    def test_a_replacing_proposal_names_the_fact_it_replaces(self):
        from jeeves.memory import service as memory

        memory.add_fact("Kalle ist Karl Ebner und hat ebner@gdsinfo.de", by_user=self.user)
        memory.propose_facts(
            ["Kalle = Karl Ebner (ebner@gdsinfo.de), nutzt TCC mit NinjaTrader 8."],
            run_urn="jeeves:run:1",
            on_behalf_of=self.user,
        )
        response = self.client.get("/gedaechtnis/")
        self.assertContains(response, "Ersetzt nach Bestätigung:")
        # The replaced fact is named once as replaced, not again as "similar" on the proposal.
        self.assertContains(response, "Ähnlich wie:", count=1)

    def test_unknown_decision_and_foreign_fact_are_404(self):
        from jeeves.memory import service as memory

        other = get_user_model().objects.create_user("fremd")
        [fact] = memory.propose_facts(["A"], run_urn="jeeves:run:1", on_behalf_of=other)
        self.assertEqual(self.client.post(f"/gedaechtnis/{fact.pk}/confirm/").status_code, 404)
        self.assertEqual(self.client.post(f"/gedaechtnis/{fact.pk}/delete/").status_code, 404)
        self.assertEqual(self.client.get(f"/gedaechtnis/{fact.pk}/confirm/").status_code, 405)


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class ConnectionsPageTests(TestCase):
    def setUp(self):
        from jeeves.connections.models import Connection

        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.conn = Connection.objects.create(
            name="KiGis",
            slug="kigis",
            kind="mcp",
            config={"url": "https://k.example/mcp", "auth": "oauth"},
        )

    def test_page_lists_connections_with_login_state(self):
        response = self.client.get("/verbindungen/")
        self.assertContains(response, "KiGis")
        self.assertContains(response, "Anmeldung nötig")

    def test_login_redirects_and_callback_connects(self):
        from unittest import mock

        from jeeves.connections import oauth

        pending = oauth.Pending(
            self.conn.pk, "s1", "v1", "http://testserver/verbindungen/oauth/callback/"
        )
        with (
            override_settings(DEBUG=True),
            mock.patch(
                "jeeves.web.views.oauth.start",
                return_value=("https://k.example/authorize?x=1", pending),
            ) as start,
        ):
            response = self.client.post(f"/verbindungen/{self.conn.pk}/anmelden/")
        self.assertRedirects(
            response, "https://k.example/authorize?x=1", fetch_redirect_response=False
        )
        self.assertEqual(start.call_args.kwargs["redirect_uri"], pending.redirect_uri)
        with mock.patch("jeeves.web.views.oauth.finish") as finish:
            finish.return_value.connection = self.conn
            response = self.client.get(
                "/verbindungen/oauth/callback/", {"state": "s1", "code": "c"}
            )
        self.assertRedirects(response, "/verbindungen/")
        self.assertEqual(finish.call_args.args[0]["state"], "s1")
        self.assertNotIn("jeeves_oauth_pending", self.client.session)

    def _tools(self):
        from jeeves.connections.catalogue import ToolSpec, sync_tools
        from jeeves.connections.models import Tool

        sync_tools(
            self.conn,
            [
                ToolSpec("belege_suchen", "Sucht Belege", {}, {"readOnlyHint": True}),
                ToolSpec("beleg_anlegen", "", {}, {"readOnlyHint": False}),
                ToolSpec("vertrag_kuendigen", "", {}, {"destructiveHint": True}),
            ],
            on_behalf_of=self.user,
        )
        return {t.name: t for t in Tool.objects.all()}

    def test_tool_list_shows_unclassified_tools_with_suggestions(self):
        from jeeves.connections.catalogue import classify_tool

        tools = self._tools()
        classify_tool(tools["beleg_anlegen"], "write", by_user=self.user)
        response = self.client.get("/verbindungen/")
        self.assertContains(response, "Werkzeuge einstufen")
        self.assertContains(response, f'value="{tools["belege_suchen"].pk}:')
        self.assertNotContains(response, f'value="{tools["beleg_anlegen"].pk}:')
        self.assertContains(response, 'data-suggestion="blocked"')
        self.assertContains(response, "kritisch")
        response = self.client.get("/verbindungen/", {"einstufung": "", "q": "anlegen"})
        self.assertContains(response, f'value="{tools["beleg_anlegen"].pk}:')
        self.assertNotContains(response, f'value="{tools["belege_suchen"].pk}:')

    def test_bulk_classify_only_ticked_tools_and_keeps_the_filter(self):
        from jeeves.connections.models import Tool

        tools = self._tools()
        ticked = [f"{t.pk}:{t.schema_hash}" for t in tools.values() if t.name != "beleg_anlegen"]
        response = self.client.post(
            "/verbindungen/werkzeuge/einstufen/",
            {"tool": ticked, "classification": "suggested", "verbindung": str(self.conn.pk)},
        )
        self.assertRedirects(
            response,
            f"/verbindungen/?verbindung={self.conn.pk}&einstufung=unclassified&q=#werkzeuge",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            dict(Tool.objects.values_list("name", "classification")),
            {
                "belege_suchen": "read",
                "beleg_anlegen": "unclassified",
                "vertrag_kuendigen": "blocked",
            },
        )

    def test_bulk_classify_refuses_a_stale_fingerprint_and_bad_input(self):
        from jeeves.connections.models import Tool

        tool = self._tools()["beleg_anlegen"]
        response = self.client.post(
            "/verbindungen/werkzeuge/einstufen/",
            {"tool": [f"{tool.pk}:{'0' * 64}"], "classification": "write"},
            follow=True,
        )
        self.assertContains(response, "übersprungen")
        for data in (
            {"classification": "write"},
            {"tool": ["x"], "classification": "write"},
            {"tool": [f"{tool.pk}:{tool.schema_hash}"], "classification": "unclassified"},
        ):
            response = self.client.post("/verbindungen/werkzeuge/einstufen/", data, follow=True)
            self.assertContains(response, "mindestens ein Werkzeug")
        self.assertEqual(Tool.objects.get(pk=tool.pk).classification, "unclassified")
        self.assertEqual(self.client.get("/verbindungen/werkzeuge/einstufen/").status_code, 405)

    def test_login_without_https_is_refused_in_production(self):
        response = self.client.post(f"/verbindungen/{self.conn.pk}/anmelden/", follow=True)
        self.assertContains(response, "not_https")

    def test_refused_login_shows_the_servers_explanation_escaped(self):
        from unittest import mock

        from jeeves.connections import oauth

        error = oauth.OAuthError(
            "Registration refused.",
            reason="registration_400",
            detail="invalid_redirect_uri: <b>not allowed</b>",
        )
        with (
            override_settings(DEBUG=True),
            mock.patch("jeeves.web.views.oauth.start", side_effect=error),
        ):
            response = self.client.post(f"/verbindungen/{self.conn.pk}/anmelden/", follow=True)
        self.assertContains(
            response,
            "Anmeldung nicht möglich (registration_400): "
            "invalid_redirect_uri: &lt;b&gt;not allowed&lt;/b&gt;",
        )

    def test_cancelled_login_shows_the_servers_error(self):
        response = self.client.get(
            "/verbindungen/oauth/callback/",
            {"error": "access_denied", "error_description": "User denied"},
            follow=True,
        )
        self.assertContains(response, "Anmeldung abgebrochen: access_denied: User denied")

    def test_callback_without_pending_login_fails_safely(self):
        response = self.client.get(
            "/verbindungen/oauth/callback/", {"state": "x", "code": "c"}, follow=True
        )
        self.assertContains(response, "state_mismatch")


class DraftReviewTests(TestCase):
    def setUp(self):
        from jeeves.skills.tests import write_skill

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "repo").mkdir()
        write_skill(root / "repo")
        self.dirs = override_settings(
            JEEVES_SKILLS_DIR=str(root / "repo"), JEEVES_LOCAL_SKILLS_DIR=str(root / "local")
        )
        self.dirs.enable()
        self.root = root
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)

    def tearDown(self):
        self.dirs.disable()
        self.tmp.cleanup()

    def draft(self):
        from jeeves.skills import drafts

        md = (self.root / "repo/triage/SKILL.md").read_text().replace("name: triage", "name: notiz")
        yml = (self.root / "repo/triage/jeeves.yaml").read_text()
        return drafts.save("notiz", md, yml, on_behalf_of=self.user)

    def test_disabled_skill_is_marked_in_studio_and_left_out_of_the_upload_bar(self):
        from jeeves.web.forms import skill_choices

        with override_settings(JEEVES_SKILLS_DISABLED=["triage"]):
            self.assertNotIn("triage", [value for value, _ in skill_choices()])
            response = self.client.get(reverse("web:studio"))
        self.assertContains(response, "in dieser Instanz abgeschaltet")
        self.assertIn("triage", [value for value, _ in skill_choices()])

    def test_studio_shows_draft_and_accept_activates_it(self):
        draft = self.draft()
        self.assertContains(self.client.get("/studio/"), "Skill-Entwürfe")
        self.client.post(f"/studio/entwuerfe/{draft.pk}/accept/")
        self.assertTrue((self.root / "local/notiz/SKILL.md").is_file())

    def test_foreign_draft_and_unknown_decision_are_404(self):
        draft = self.draft()
        self.assertEqual(
            self.client.post(f"/studio/entwuerfe/{draft.pk}/publish/").status_code, 404
        )
        other = get_user_model().objects.create_user("fremd")
        self.client.force_login(other)
        self.assertEqual(self.client.post(f"/studio/entwuerfe/{draft.pk}/accept/").status_code, 404)


class ConnectionSyncErrorTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.conn = Connection.objects.create(
            name="Agira", slug="agira", kind="mcp", config={"url": "https://a.example/mcp/"}
        )

    def test_failed_sync_names_the_cause_and_a_hint(self):
        from jeeves.connections.mcp_client import McpError

        with mock.patch(
            "jeeves.web.views.sync_connection_tools",
            side_effect=McpError("x", error_type="HTTP 421"),
        ):
            response = self.client.post(
                reverse("web:connection_tools", args=[self.conn.pk]), follow=True
            )
        self.assertContains(response, "Abgleich fehlgeschlagen (HTTP 421).")
        self.assertContains(response, "erlaubten Hosts")


class BuiltInToolSyncTests(TestCase):
    """Every connection kind with built-in write tools can be synced and classified in the app."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)

    def test_github_issue_and_action_connections_list_their_tool(self):
        for kind, slug, config, tool in (
            (
                Connection.Kind.GITHUB_ISSUES,
                "github-issues-jeeves",
                {"owners": ["gdsanger"]},
                "create_issue",
            ),
            (
                Connection.Kind.GITHUB_ACTIONS,
                "github-actions",
                {"repo": "gdsanger/Jeeves"},
                "dispatch_agent",
            ),
        ):
            with self.subTest(kind=kind):
                conn = Connection.objects.create(name=slug, slug=slug, kind=kind, config=config)
                self.assertContains(
                    self.client.get(reverse("web:connections")),
                    reverse("web:connection_tools", args=[conn.pk]),
                )
                self.client.post(reverse("web:connection_tools", args=[conn.pk]))
                row = Tool.objects.get(connection=conn, name=tool)
                self.assertEqual(row.classification, Tool.Classification.UNCLASSIFIED)


class IsolatedIncludesKeepTheCsrfTokenContract(SimpleTestCase):
    """`{% include ... only %}` drops context-processor values, `csrf_token` among them.

    A partial with a POST form included that way renders an empty token and every click on
    it ends in "CSRF-Verifizierung fehlgeschlagen". The include must hand the token through.
    """

    INCLUDE = re.compile(r'{%\s*include\s+"([^"]+)"([^%]*?)\bonly\s*%}')

    def test_includes_with_only_pass_the_token_to_partials_with_a_form(self):
        templates = Path(__file__).parent / "templates"
        offenders = []
        for page in templates.rglob("*.html"):
            for match in self.INCLUDE.finditer(page.read_text()):
                partial = templates / match.group(1)
                if not partial.exists() or "csrf_token" not in partial.read_text():
                    continue
                if "csrf_token=csrf_token" not in match.group(2):
                    offenders.append(f"{page.relative_to(templates)} -> {match.group(1)}")
        self.assertEqual(offenders, [])


class NavigationTests(TestCase):
    """Seven entries at the top; inbox, mail, info and context under "Kontext"; control room,
    memory, connections and studio under "Einstellungen"; sign-out in the profile menu."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "christian", password="pw", first_name="Christian", last_name="Angermeier"
        )
        self.client.force_login(self.user)

    def nav(self, url):
        html = self.client.get(url).content.decode()
        return html[html.index('<nav id="main-nav"') : html.index("</nav>")]

    def test_top_level_entries(self):
        nav = self.nav(reverse("web:home"))
        top = re.findall(r"\n  <a [^>]*>([^<]+)</a>|<summary[^>]*>([^<]+)</summary>", nav)
        labels = [a or b for a, b in top]
        self.assertEqual(
            labels,
            ["Übersicht", "Chat", "Aufgaben", "Vorgänge", "Support", "Kontext", "Einstellungen"],
        )

    def test_groups_hold_their_pages_and_mark_the_current_one(self):
        nav = self.nav(reverse("web:memory"))
        groups = nav.split('<details class="nav-group"')
        self.assertEqual(len(groups), 3)
        for url in ("web:inbox", "web:mail", "web:info", "web:context", "web:researches"):
            self.assertIn(f'href="{reverse(url)}"', groups[1])
        for url in (
            "web:control_room",
            "web:memory",
            "web:connections",
            "web:studio",
            "web:brands",
        ):
            self.assertIn(f'href="{reverse(url)}"', groups[2])
        self.assertIn('<summary class="on">Einstellungen', groups[2])
        self.assertIn('<summary class="">Kontext', groups[1])

    def test_profile_menu_shows_who_and_signs_out(self):
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, ">CA</summary>")
        self.assertContains(response, "Christian Angermeier")
        self.assertContains(response, reverse("logout"))
        self.assertContains(response, reverse("web:profile"))
        self.assertNotContains(response, reverse("admin:index"))
        self.user.is_staff = True
        self.user.save()
        self.assertContains(self.client.get(reverse("web:home")), reverse("admin:index"))

    def test_profile_page_saves_name_and_email(self):
        response = self.client.post(
            reverse("web:profile"),
            {"first_name": "Chris", "last_name": "A", "email": "c@example.org"},
        )
        self.assertRedirects(response, reverse("web:profile"))
        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, self.user.email), ("Chris", "c@example.org"))
        page = self.client.post(reverse("web:profile"), {"email": "kein-mail"})
        self.assertEqual(page.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "c@example.org")

    def test_initials_fall_back_to_the_user_name(self):
        from jeeves.web.context_processors import initials

        self.assertEqual(initials(get_user_model()(username="jeeves")), "JE")
