"""Repeated choices become reversible rule suggestions (ADR 0127)."""

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.orchestration import learned_rules as learning
from jeeves.orchestration.models import Decision, LearnedSuggestion
from jeeves.rules.engine import active_rules
from jeeves.rules.models import Rule
from jeeves.skills.models import SkillRun

SKILL = "incoming-invoice-to-kigis"


class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.now = timezone.now()

    def case(
        self,
        outcome=Decision.Outcome.APPROVED,
        *,
        supplier="Hetzner Online GmbH",
        contexts=("perculasoft",),
        days_ago=1,
        link_known=True,
        status=SkillRun.Status.OK,
        execution=Decision.Execution.OK,
        when=None,
    ):
        when = when or self.now - timedelta(days=days_ago)
        run = SkillRun.objects.create(
            skill=SKILL,
            skill_version="1.0",
            status=status,
            inputs={"upload_urn": "jeeves:upload:1", "filename": "r.pdf"},
            result={"supplier": supplier, "invoice_number": "1"},
            confidence=0.9,
            contexts=list(contexts),
            task_urn="jeeves:task:1",
            on_behalf_of=self.user,
            finished_at=when,
        )
        proposal = Proposal.objects.create(
            skill=SKILL,
            run_urn=str(run.urn),
            category="C",
            status="executed",
            title=f"Rechnung {supplier}",
            actions=[],
            fingerprint="f",
            on_behalf_of=self.user,
        )
        Decision.objects.create(
            proposal=proposal,
            on_behalf_of=self.user,
            skill=SKILL,
            version="1.0",
            run_urn=str(run.urn),
            link_known=link_known,
            category="C",
            outcome=outcome,
            execution=execution,
            proposed_at=when,
            decided_at=when,
        )
        return run

    def cases(self, approved, others=0, **kwargs):
        for _ in range(approved):
            self.case(**kwargs)
        for _ in range(others):
            self.case(Decision.Outcome.EDITED, **kwargs)

    def open_suggestion(self):
        self.cases(10)
        learning.detect(self.user)
        return LearnedSuggestion.objects.get()


class DetectTests(Base):
    def test_nine_examples_give_no_suggestion(self):
        self.cases(9)
        self.assertEqual(learning.detect(self.user), 0)
        self.assertFalse(LearnedSuggestion.objects.exists())

    def test_nine_consistent_of_ten_give_a_reviewable_candidate(self):
        self.cases(9, others=1)
        self.assertEqual(learning.detect(self.user), 1)
        row = LearnedSuggestion.objects.get()
        self.assertEqual(row.status, "open")
        self.assertEqual((row.evidence["decisions"], row.evidence["agreement"]), (10, 90))
        self.assertEqual(len(row.evidence["exceptions"]), 1)
        self.assertEqual(
            row.candidate["conditions"],
            [
                {"field": "result.supplier", "op": "eq", "value": "Hetzner Online GmbH"},
                {"field": "context", "op": "contains", "value": "perculasoft"},
            ],
        )
        self.assertEqual(row.candidate["effect"], {"category": "A"})
        # Nothing was activated.
        self.assertFalse(Rule.objects.exists())

    def test_eight_of_ten_is_not_enough(self):
        self.cases(8, others=2)
        self.assertEqual(learning.detect(self.user), 0)

    def test_automatic_incomplete_old_and_failed_runs_do_not_count(self):
        self.cases(9)
        self.case(Decision.Outcome.BY_RULE)
        self.case(Decision.Outcome.EXPIRED)
        self.case(link_known=False)
        self.case(days_ago=91)
        self.case(status=SkillRun.Status.UNCLEAR)
        self.assertEqual(learning.detect(self.user), 0)

    def test_other_contexts_do_not_count_together(self):
        self.cases(5)
        self.cases(5, contexts=("privat",))
        self.assertEqual(learning.detect(self.user), 0)

    def test_detection_is_idempotent(self):
        self.cases(10)
        learning.detect(self.user)
        learning.detect(self.user)
        self.assertEqual(LearnedSuggestion.objects.count(), 1)


class ChoiceTests(Base):
    def test_declined_suggestion_stays_muted_for_the_selected_period(self):
        row = self.open_suggestion()
        learning.decline(row, days=30, by_user=self.user)
        self.cases(3)
        learning.detect(self.user)
        row.refresh_from_db()
        self.assertEqual(row.status, "declined")
        later = self.now + timedelta(days=31)
        for _ in range(10):
            self.case(when=later - timedelta(days=1))
        learning.detect(self.user, now=later)
        row.refresh_from_db()
        self.assertEqual(row.status, "open")

    def test_changed_candidate_requires_a_new_preview(self):
        row = self.open_suggestion()
        learning.preview(row, by_user=self.user)
        self.assertTrue(learning.preview_is_current(row))
        changed = dict(row.candidate, effect={"category": "B"})
        learning.edit(row, json.dumps(changed), by_user=self.user)
        row.refresh_from_db()
        self.assertFalse(learning.preview_is_current(row))
        with self.assertRaises(learning.LearningError) as ctx:
            learning.accept(row, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "preview")
        learning.preview(row, by_user=self.user)
        rule = learning.accept(row, by_user=self.user)
        self.assertEqual(rule.effect, {"category": "B"})

    def test_new_active_rule_makes_the_preview_stale(self):
        row = self.open_suggestion()
        learning.preview(row, by_user=self.user)
        Rule.objects.create(name="x", skill=SKILL, conditions=[], effect={"category": "C"})
        self.assertIn("preview", learning.constraints(row))

    def test_a_learned_rule_never_sets_a_target(self):
        row = self.open_suggestion()
        bad = dict(row.candidate, effect={"category": "A", "targets": {"x": "y"}})
        with self.assertRaises(learning.LearningError) as ctx:
            learning.edit(row, json.dumps(bad), by_user=self.user)
        self.assertEqual(ctx.exception.reason, "effect")

    def test_conflict_in_the_preview_blocks_activation(self):
        self.cases(9, others=1)
        learning.detect(self.user)
        row = LearnedSuggestion.objects.get()
        learning.preview(row, by_user=self.user)
        self.assertEqual(row.simulation.result["changes"]["conflicts"], 1)
        self.assertIn("conflicts", learning.constraints(row))
        with self.assertRaises(learning.LearningError):
            learning.accept(row, by_user=self.user)
        # Seen and confirmed by the person: it may be taken over.
        self.assertEqual(learning.constraints(row, conflicts_seen=True), [])
        learning.accept(row, by_user=self.user, conflicts_seen=True)

    def test_accept_records_previous_version_and_actor_and_revert_restores_it(self):
        existing = Rule.objects.create(
            name="Bestand", skill=SKILL, priority=10, conditions=[], effect={"contexts": ["x"]}
        )
        row = self.open_suggestion()
        learning.preview(row, by_user=self.user)
        before = [r.pk for r in active_rules(SKILL)]
        rule = learning.accept(row, by_user=self.user)
        row.refresh_from_db()
        self.assertEqual(row.status, "accepted")
        self.assertEqual(row.decided_by, self.user)
        self.assertEqual([r["id"] for r in row.previous_rules], [existing.pk])
        self.assertIn(rule.pk, [r.pk for r in active_rules(SKILL)])
        self.assertTrue(
            AuditEntry.objects.filter(
                action="orchestration.learned_suggestion_accepted", actor_user=self.user
            ).exists()
        )
        learning.revert(row, by_user=self.user)
        self.assertEqual([r.pk for r in active_rules(SKILL)], before)
        rule.refresh_from_db()
        self.assertFalse(rule.enabled)  # kept as history
        row.refresh_from_db()
        self.assertEqual(row.status, "reverted")
        # Reverted stays quiet: detection does not reopen it.
        learning.detect(self.user)
        row.refresh_from_db()
        self.assertEqual(row.status, "reverted")

    def test_pattern_gone_blocks_activation(self):
        row = self.open_suggestion()
        learning.preview(row, by_user=self.user)
        self.cases(0, others=3)
        self.assertIn("pattern", learning.constraints(row))


class MonitorTests(Base):
    def test_failures_after_activation_are_a_regression(self):
        row = self.open_suggestion()
        learning.preview(row, by_user=self.user)
        learning.accept(row, by_user=self.user)
        row.refresh_from_db()
        later = row.activated_at + timedelta(hours=1)
        self.case(Decision.Outcome.BY_RULE, when=later)
        self.assertFalse(learning.monitor(row)["regression"])
        self.case(Decision.Outcome.BY_RULE, when=later, execution=Decision.Execution.FAILED)
        self.case(Decision.Outcome.BY_RULE, supplier="Andere", when=later)
        result = learning.monitor(row)
        self.assertEqual((result["total"], result["automatic"], result["failed"]), (2, 2, 1))
        self.assertTrue(result["regression"])
        self.assertEqual(learning.regressions(self.user), [row])


class ThresholdTests(Base):
    def test_defaults_come_from_the_settings(self):
        self.assertEqual(learning.thresholds(self.user), learning.Thresholds(90, 10, 90))

    def test_own_thresholds_change_window_count_and_share(self):
        learning.configure(
            self.user, window_days=30, min_decisions=5, min_agreement=80, by_user=self.user
        )
        self.cases(4, others=1, days_ago=10)
        self.case(days_ago=40)  # outside the 30-day window
        self.assertEqual(learning.detect(self.user), 1)
        row = LearnedSuggestion.objects.get()
        self.assertEqual((row.evidence["decisions"], row.evidence["window_days"]), (5, 30))
        self.assertTrue(
            AuditEntry.objects.filter(action="orchestration.learning_configured").exists()
        )

    def test_stricter_thresholds_block_an_open_suggestion(self):
        row = self.open_suggestion()
        learning.preview(row, by_user=self.user)
        learning.configure(
            self.user, window_days=90, min_decisions=20, min_agreement=90, by_user=self.user
        )
        self.assertIn("pattern", learning.constraints(row))

    def test_thresholds_outside_the_bounds_are_refused(self):
        for values in (
            {"window_days": 7, "min_decisions": 10, "min_agreement": 90},
            {"window_days": 90, "min_decisions": 2, "min_agreement": 90},
            {"window_days": 90, "min_decisions": 10, "min_agreement": 50},
        ):
            with self.assertRaises(learning.LearningError):
                learning.configure(self.user, **values, by_user=self.user)
        self.assertEqual(learning.thresholds(self.user), learning.default_thresholds())


class ViewTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_list_detail_preview_and_accept_through_the_app(self):
        self.cases(10)
        self.client.post(reverse("web:learned_detect"))
        row = LearnedSuggestion.objects.get()
        self.assertContains(self.client.get(reverse("web:learned_suggestions")), "Hetzner")
        page = self.client.get(reverse("web:learned_suggestion", args=[row.pk]))
        self.assertContains(page, "Erst die Vorschau")
        self.client.post(reverse("web:learned_suggestion_action", args=[row.pk, "vorschau"]))
        self.client.post(reverse("web:learned_suggestion_action", args=[row.pk, "uebernehmen"]))
        row.refresh_from_db()
        self.assertEqual(row.status, "accepted")
        self.assertContains(self.client.get(reverse("web:control_room")), "Vorschläge aus deinen")

    def test_thresholds_are_set_and_reset_in_the_app(self):
        url = reverse("web:learned_settings")
        data = {"window_days": "30", "min_decisions": "8", "min_agreement": "85"}
        self.client.post(url, data)
        self.assertEqual(learning.thresholds(self.user), learning.Thresholds(30, 8, 85))
        self.assertContains(self.client.get(reverse("web:learned_suggestions")), "in 30 Tagen")
        self.client.post(url, {**data, "min_decisions": "1"})
        self.assertEqual(learning.thresholds(self.user).min_decisions, 8)
        self.client.post(url, {**data, "reset": "1"})
        self.assertEqual(learning.thresholds(self.user), learning.default_thresholds())

    def test_other_users_suggestion_is_not_found(self):
        other = get_user_model().objects.create_user("x", password="pw")
        row = LearnedSuggestion.objects.create(
            on_behalf_of=other,
            skill=SKILL,
            field="result.supplier",
            value="v",
            key="k",
            evidence={},
            evidence_hash="h",
            candidate={},
        )
        self.assertEqual(
            self.client.get(reverse("web:learned_suggestion", args=[row.pk])).status_code, 404
        )
