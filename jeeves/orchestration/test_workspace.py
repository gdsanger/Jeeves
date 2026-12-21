"""The home page as a daily workspace (ADR 0122)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.orchestration import workspace
from jeeves.orchestration.models import Autonomy, Commitment, Notice, Todo

ACTION = {"name": "a", "connection": "agira", "tool": "t", "arguments": {"x": 1}, "target_args": []}
MIDDAY = datetime(2026, 12, 20, 11, 0, tzinfo=UTC)
STATIC = Path(__file__).resolve().parents[1] / "web" / "static" / "jeeves"


class WorkspaceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)

    def proposal(self, title, *, unclear=False, expires_in=None):
        p = approvals.create(
            skill="triage",
            run_urn="jeeves:run:1",
            category="C",
            title=title,
            actions=[ACTION],
            on_behalf_of=self.user,
            unclear=unclear,
        )
        p.expires_at = timezone.now() + expires_in if expires_in is not None else None
        p.save(update_fields=["expires_at"])
        return p

    def notice(self, source, key, title):
        return Notice.objects.create(
            source=source,
            key=key,
            title=title,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )

    @patch("django.utils.timezone.now", return_value=MIDDAY)
    def test_expiring_approvals_and_failures_come_first(self, _now):
        self.notice("agira-attention", "1", "Agira wartet")
        self.proposal("Alt")
        self.notice("health", "worker", "Worker steht")
        expiring = self.proposal("Läuft ab", expires_in=timedelta(minutes=30))
        later = self.proposal("Läuft später ab", expires_in=timedelta(days=3))
        titles = [i["title"] for i in workspace.decisions(self.user)["items"]]
        self.assertEqual(titles, ["Läuft ab", "Worker steht", "Alt", later.title, "Agira wartet"])
        self.assertEqual(workspace.decisions(self.user)["first"]["proposal"], expiring)

    @patch("django.utils.timezone.now", return_value=MIDDAY)
    def test_highest_priority_decision_is_one_click_away_and_back_keeps_the_way(self, _now):
        self.proposal("Alt")
        top = self.proposal("Dringend", expires_in=timedelta(hours=1))
        home = self.client.get(reverse("web:home"))
        path = reverse("web:proposal", args=[top.pk]) + "?von=start"
        self.assertContains(home, f'href="{path}" data-next-decision')
        page = self.client.get(path)
        self.assertContains(page, "data-back-home")
        self.assertContains(page, reverse("web:home") + "#needs")
        # The way back survives a redirect after the decision (no ?von= any more).
        again = self.client.get(reverse("web:proposal", args=[top.pk]))
        self.assertContains(again, "data-back-home")

    def test_completed_decision_disappears_on_refresh(self):
        p = self.proposal("Prüfen", unclear=True)
        self.assertContains(self.client.get(reverse("web:live_needs")), "Prüfen")
        self.client.post(reverse("web:proposal_reject", args=[p.pk]))
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.DISMISSED)
        self.assertNotContains(self.client.get(reverse("web:live_needs")), "Prüfen")
        self.assertContains(self.client.get(reverse("web:live_done")), "Prüfen")

    def test_completed_todo_listed_under_done_today(self):
        todo = Todo.objects.create(on_behalf_of=self.user, text="Rechnung", title="Rechnung")
        self.client.post(reverse("web:todo_action", args=[todo.pk, "erledigt"]))
        self.assertContains(self.client.get(reverse("web:live_done")), "Rechnung")

    def test_empty_day(self):
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, "Nichts offen. Alles erledigt.")
        self.assertContains(home, "Heute ist noch nichts abgeschlossen.")
        self.assertContains(home, "Diese Woche ist keine bestätigte Zusage fällig.")
        self.assertNotContains(home, "data-next-decision")

    def test_many_pending_decisions(self):
        for n in range(20):
            self.proposal(f"Vorschlag {n}")
        home = self.client.get(reverse("web:home"))
        self.assertEqual(home.context["decisions"]["count"], 20)
        self.assertEqual(len(home.context["decisions"]["items"]), workspace.SHOWN)
        self.assertContains(home, "Alle 20 anzeigen")
        self.assertContains(home, "Als Nächstes: Vorschlag 0")

    def test_paused_system_keeps_the_emergency_stop_at_hand(self):
        Autonomy.objects.create(paused=True)
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, "Angehalten")
        self.assertContains(home, "Fortsetzen")
        self.assertContains(home, reverse("web:autonomy_toggle"))

    def test_open_promises_card(self):
        Commitment.objects.create(
            on_behalf_of=self.user,
            direction=Commitment.Direction.MINE,
            what="Angebot schicken",
            counterparty="Kalle",
            due_on=timezone.localdate() - timedelta(days=1),
        )
        Commitment.objects.create(
            on_behalf_of=self.user,
            direction=Commitment.Direction.THEIRS,
            what="Fern",
            counterparty="Bea",
            due_on=timezone.localdate() + timedelta(days=30),
        )
        card = self.client.get(reverse("web:live_promises"))
        self.assertContains(card, "Angebot schicken")
        self.assertContains(card, "überfällig")
        self.assertNotContains(card, "Fern")

    def test_details_moved_to_the_control_room(self):
        home = self.client.get(reverse("web:home"))
        self.assertNotContains(home, "KI-Kosten heute")
        self.assertContains(home, reverse("web:control_room") + "#systeme")
        room = self.client.get(reverse("web:control_room"))
        self.assertContains(room, 'id="systeme"')
        self.assertContains(room, "KI-Kosten heute")


class WorkspaceContracts(TestCase):
    """Every refreshed card on the home page can be folded, and a refresh never replaces a card
    the person is typing in or has focused."""

    def test_polled_home_cards_carry_a_fold_key(self):
        user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(user)
        html = self.client.get(reverse("web:home")).content.decode()
        for card_id in ("needs", "day-plan", "agenda", "promises", "done-today", "info"):
            self.assertRegex(html, rf'<div id="{card_id}"[^>]*data-fold="')

    def test_refresh_guard_is_loaded_and_checks_focus_and_input(self):
        script = (STATIC / "workspace.js").read_text()
        self.assertIn("htmx:beforeSwap", script)
        self.assertIn("document.activeElement", script)
        self.assertIn("defaultValue", script)
        # Only the card's own poll is held back; a click inside the card is swapped in.
        self.assertIn("source !== target", script)
        self.assertIn("requestConfig", script)
        base = (Path(__file__).resolve().parents[1] / "web/templates/web/base.html").read_text()
        self.assertIn("jeeves/workspace.js", base)
