from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.context.models import Matter
from jeeves.orchestration import capability_checks
from jeeves.orchestration import capability_observations as observations
from jeeves.orchestration.models import CapabilityGap, CapabilityObservation, Task

QUOTE = "Kündigungsfristen musste ich von Hand überwachen."


class CapabilityObservationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="christian")
        cls.other = get_user_model().objects.create_user(username="other")

    def check(self, matter=None, *, user=None, result_status="gap"):
        user = user or self.user
        matter = matter or Matter.objects.create(on_behalf_of=user, title="Vertrag", notes=QUOTE)
        return Task.objects.create(
            name=capability_checks.NAME,
            kind=Task.Kind.CAPABILITY,
            origin=Task.Origin.USER,
            origin_urn=str(matter.urn),
            status=Task.Status.DONE,
            on_behalf_of=user,
            result={"status": result_status, "evidence": QUOTE, "explanation": "Fristen filtern."},
        )

    def test_confirm_reuses_the_normalized_title_and_is_idempotent(self):
        first, second = self.check(), self.check()
        row = observations.confirm(first.pk, user=self.user, title=" Kündigungsfristen   prüfen ")
        other = observations.confirm(second.pk, user=self.user, title="KÜNDIGUNGSFRISTEN prüfen")
        self.assertEqual(row.gap, other.gap)
        self.assertEqual(row.gap.title, "Kündigungsfristen prüfen")
        self.assertEqual(observations.confirm(first.pk, user=self.user, title="Neu"), row)
        self.assertEqual(CapabilityGap.objects.count(), 1)
        self.assertEqual(CapabilityObservation.objects.count(), 2)
        self.assertEqual(observations.overview(self.user).get().source_count, 2)
        self.assertEqual(
            AuditEntry.objects.filter(action="orchestration.capability_observed").count(), 2
        )

    def test_merge_preserves_all_checks_counts_sources_once_and_keeps_aliases(self):
        matter = Matter.objects.create(on_behalf_of=self.user, title="Vertrag", notes=QUOTE)
        a, b, c = self.check(matter), self.check(matter), self.check()
        old = observations.confirm(a.pk, user=self.user, title="Alt").gap
        middle = observations.confirm(b.pk, user=self.user, title="Mitte").gap
        target = observations.confirm(c.pk, user=self.user, title="Ziel").gap
        observations.merge(old.pk, middle.pk, user=self.user)
        observations.merge(middle.pk, target.pk, user=self.user)
        self.assertEqual(observations.merge(old.pk, middle.pk, user=self.user), target)
        old.refresh_from_db()
        middle.refresh_from_db()
        self.assertEqual((old.merged_into_id, middle.merged_into_id), (target.pk, target.pk))
        self.assertEqual(
            set(target.observations.values_list("task_id", flat=True)), {a.pk, b.pk, c.pk}
        )
        self.assertEqual(observations.overview(self.user).get().source_count, 2)
        alias = observations.confirm(self.check().pk, user=self.user, title="alt")
        self.assertEqual(alias.gap, target)

    def test_unconfirmed_and_other_owners_checks_are_rejected(self):
        for state in ("setup", "unclear", "available"):
            with self.subTest(state=state), self.assertRaises(observations.ObservationError):
                observations.confirm(
                    self.check(result_status=state).pk, user=self.user, title="Test"
                )
        their = self.check(user=self.other)
        with self.assertRaises(observations.ObservationError):
            observations.confirm(their.pk, user=self.user, title="Test")
        foreign = observations.confirm(their.pk, user=self.other, title="Fremd").gap
        with self.assertRaises(observations.ObservationError):
            observations.confirm(self.check().pk, user=self.user, group_id=foreign.pk)
        own = observations.confirm(self.check().pk, user=self.user, title="Fremd").gap
        self.assertNotEqual(own.pk, foreign.pk)
        with self.assertRaises(observations.ObservationError):
            observations.merge(own.pk, foreign.pk, user=self.user)

    def test_confirm_and_combine_from_the_ui(self):
        self.client.force_login(self.user)
        first = self.check()
        check_url = reverse(
            "web:capability_check", args=["matter", first.origin_urn.split(":")[-1]]
        )
        action = reverse("web:capability_observation", args=[first.pk])
        self.assertContains(self.client.get(check_url), action)
        response = self.client.post(action, {"title": "Fristen verwalten"})
        group = CapabilityGap.objects.get()
        url = reverse("web:capability_gap", args=[group.pk])
        self.assertRedirects(response, url)
        self.assertContains(self.client.get(url), QUOTE)
        self.assertContains(self.client.get(url), "1 Quelle")
        second = self.check()
        self.assertRedirects(
            self.client.post(
                reverse("web:capability_observation", args=[second.pk]), {"group": group.pk}
            ),
            url,
        )
        self.assertContains(self.client.get(url), "2 Quellen")
        other = observations.confirm(self.check().pk, user=self.user, title="Doppelt").gap
        merge_url = reverse("web:capability_gap_merge", args=[other.pk])
        self.assertEqual(self.client.get(merge_url).status_code, 405)
        self.assertRedirects(self.client.post(merge_url, {"target": group.pk}), url)
        self.assertRedirects(self.client.get(reverse("web:capability_gap", args=[other.pk])), url)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(action, {"title": "Fremd"}).status_code, 404)
