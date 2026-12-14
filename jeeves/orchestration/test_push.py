"""Web push to the person's devices (ADR 0082): only what is new and matters, once, briefly."""

import json
from datetime import datetime, time, timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections import webpush
from jeeves.connections.models import Connection, Mailbox, SentMail
from jeeves.orchestration import push
from jeeves.orchestration.models import (
    Autonomy,
    Notice,
    PushItem,
    PushSettings,
    PushSubscription,
    Todo,
)
from jeeves.orchestration.schedules import wanted

PUBLIC, PRIVATE = webpush.generate_keys()
VAPID = {
    "JEEVES_VAPID_PUBLIC_KEY": PUBLIC,
    "JEEVES_VAPID_PRIVATE_KEY": PRIVATE,
    "JEEVES_VAPID_SUBJECT": "mailto:jeeves@example.org",
}
# A valid P-256 point and auth secret, as a browser sends them.
P256DH, _priv = webpush.generate_keys()
AUTH = "AAAAAAAAAAAAAAAAAAAAAA"
ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc"


@override_settings(**VAPID)
class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            settings.JEEVES_PRINCIPAL_USERNAME, password="pw"
        )
        self.prefs = push.settings_for(self.user)
        self.prefs.quiet_from = self.prefs.quiet_until = None
        self.prefs.baseline_at = timezone.now()
        self.prefs.save()
        self.device = PushSubscription.objects.create(
            on_behalf_of=self.user, endpoint=ENDPOINT, p256dh=P256DH, auth=AUTH, label="Mac"
        )
        patcher = mock.patch(
            "jeeves.connections.webpush.send", return_value=webpush.Result(webpush.OK, 201)
        )
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def proposal(self, title="Antwort an Sarah wegen Kündigung", **kw):
        values = {
            "skill": "draft-mail-reply",
            "run_urn": "jeeves:run:1",
            "category": "C",
            "status": Proposal.Status.PENDING,
            "title": title,
            "fingerprint": "f",
            "on_behalf_of": self.user,
        }
        values.update(kw)
        return Proposal.objects.create(**values)

    def notice(self, source="kigis-drafts", key="1", title="Rechnung an Müller 1.200 €", **kw):
        return Notice.objects.create(
            source=source,
            key=key,
            title=title,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
            **kw,
        )

    def payloads(self):
        return [c.args[3] for c in self.send.call_args_list]


class WhatIsPushedTests(Base):
    def test_a_new_proposal_is_pushed_once_with_a_link_and_without_its_title(self):
        p = self.proposal()
        self.assertEqual(push.run(), {"needs": 1})
        self.assertEqual(push.run(), {"new": 0})
        [payload] = self.payloads()
        self.assertEqual(payload["title"], "Braucht dich")
        self.assertEqual(payload["url"], reverse("web:proposal", args=[p.pk]))
        self.assertNotIn("Sarah", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(PushItem.objects.get().state, PushItem.State.SENT)

    def test_a_notice_names_only_its_source(self):
        self.notice()
        push.run()
        [payload] = self.payloads()
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("Müller", text)
        self.assertNotIn("1.200", text)
        self.assertIn("KiGis", payload["body"])

    def test_a_health_notice_is_its_own_kind_and_opens_the_control_room(self):
        self.notice(source="health", key="mail:1", title="Mail-Abruf: still", reason="Mail-Abruf")
        self.assertEqual(push.run(), {"health": 1})
        [payload] = self.payloads()
        self.assertEqual(payload["title"], "Jeeves: Störung")
        self.assertEqual(payload["body"], "Mail-Abruf")
        self.assertTrue(payload["url"].endswith("#gesundheit"))

    def test_a_notice_that_comes_back_after_being_resolved_is_pushed_again(self):
        n = self.notice()
        push.run()
        n.first_seen_at = timezone.now() + timedelta(minutes=5)
        n.save()
        self.assertEqual(push.run(), {"needs": 1})
        self.assertEqual(self.send.call_count, 2)

    def test_board_notices_are_never_pushed(self):
        self.notice(source="kigis-invoices", key="R-1")
        self.assertEqual(push.run(), {"new": 0})
        self.send.assert_not_called()

    def test_a_due_todo_and_a_follow_up_are_pushed_once_per_day(self):
        today = timezone.localdate()
        todo = Todo.objects.create(
            text="Steuerberater anrufen wegen Bescheid",
            title="Steuerberater anrufen",
            follow_up_on=today,
            due_on=today,
            on_behalf_of=self.user,
        )
        Todo.objects.create(
            text="Später", title="Später", due_on=today + timedelta(days=1), on_behalf_of=self.user
        )
        self.assertEqual(push.run(), {"due": 1})
        [payload] = self.payloads()
        self.assertEqual(payload["url"], reverse("web:todo", args=[todo.pk]))
        self.assertNotIn("Steuerberater", payload["body"])
        self.assertEqual(push.run(), {"new": 0})
        # Postponed to tomorrow and due again then: that day pushes again.
        tomorrow = today + timedelta(days=1)
        Todo.objects.filter(pk=todo.pk).update(due_on=None, follow_up_on=tomorrow)
        with mock.patch("django.utils.timezone.localdate", return_value=tomorrow):
            self.assertEqual(push.run(), {"due": 2})

    def test_todo_titles_only_when_switched_on(self):
        Todo.objects.create(
            text="Steuerberater anrufen",
            title="Steuerberater anrufen",
            due_on=timezone.localdate(),
            on_behalf_of=self.user,
        )
        self.prefs.show_titles = True
        self.prefs.save()
        push.run()
        self.assertEqual(self.payloads()[0]["body"], "Steuerberater anrufen")

    def test_a_sent_mail_due_for_follow_up_is_due_and_its_reminder_proposal_is_not_pushed(self):
        conn = Connection.objects.create(name="M365", slug="m365", kind="m365", config={})
        mailbox = Mailbox.objects.create(connection=conn, address="ca@example.org")
        SentMail.objects.create(
            mailbox=mailbox,
            graph_id="s1",
            subject="Angebot",
            recipient="sarah@example.org",
            status=SentMail.Status.WATCHING,
            follow_up_on=timezone.localdate(),
        )
        self.proposal(skill=settings.JEEVES_FOLLOW_UP_SKILL)
        self.assertEqual(push.run(), {"due": 1})
        [payload] = self.payloads()
        self.assertEqual(payload["url"], reverse("web:follow_ups"))
        self.assertNotIn("Angebot", payload["body"])

    def test_several_new_cases_of_a_kind_come_as_one_push(self):
        self.proposal()
        self.proposal(status=Proposal.Status.UNCLEAR)
        self.notice()
        self.assertEqual(push.run(), {"needs": 3})
        [payload] = self.payloads()
        self.assertIn("3 neue Einträge", payload["body"])
        self.assertTrue(payload["url"].endswith("#needs"))
        self.assertEqual(PushItem.objects.filter(state=PushItem.State.SENT).count(), 3)

    def test_a_run_is_audited_with_metadata_only(self):
        self.proposal()
        push.run()
        entry = AuditEntry.objects.get(action="orchestration.push_sent")
        self.assertEqual(entry.details["kinds"], {"needs": 1})
        self.assertEqual(entry.details["ok"], 1)
        self.assertNotIn("Sarah", json.dumps(entry.details))


class WhenNotTests(Base):
    def test_first_run_records_what_already_waits_without_a_push(self):
        self.prefs.baseline_at = None
        self.prefs.save()
        self.proposal()
        self.assertEqual(push.run(), {"baseline": 1})
        self.send.assert_not_called()
        self.assertEqual(PushItem.objects.get().state, PushItem.State.BASELINE)
        self.proposal()
        self.assertEqual(push.run(), {"needs": 1})

    def test_emergency_stop_stops_pushes_and_does_not_queue_them(self):
        Autonomy.objects.update_or_create(pk=1, defaults={"paused": True})
        self.proposal()
        self.assertEqual(push.run(), {"paused": 1})
        Autonomy.objects.filter(pk=1).update(paused=False)
        self.assertEqual(push.run(), {"new": 0})
        self.send.assert_not_called()

    def test_a_kind_switched_off_is_not_pushed_and_not_caught_up_later(self):
        self.prefs.needs = False
        self.prefs.save()
        self.proposal()
        self.notice(source="health", key="x", reason="Backup")
        self.assertEqual(push.run(), {"health": 1})
        self.prefs.needs = True
        self.prefs.save()
        self.assertEqual(push.run(), {"new": 0})
        self.assertEqual(self.send.call_count, 1)

    def test_without_a_device_nothing_floods_in_when_one_is_added(self):
        self.device.delete()
        self.proposal()
        self.assertEqual(push.run(), {"no_device": 1})
        PushSubscription.objects.create(
            on_behalf_of=self.user, endpoint=ENDPOINT, p256dh=P256DH, auth=AUTH
        )
        self.assertEqual(push.run(), {"new": 0})

    def test_quiet_hours_hold_cases_and_send_them_gathered_afterwards(self):
        self.prefs.quiet_from, self.prefs.quiet_until = time(22, 0), time(7, 0)
        self.prefs.save()
        self.proposal()
        self.proposal()
        night = timezone.make_aware(datetime(2026, 12, 15, 23, 30))
        morning = timezone.make_aware(datetime(2026, 12, 16, 7, 5))
        with mock.patch("django.utils.timezone.now", return_value=night):
            self.assertEqual(push.run(), {"quiet": 2})
        self.assertFalse(PushItem.objects.exists())
        with mock.patch("django.utils.timezone.now", return_value=morning):
            self.assertEqual(push.run(), {"needs": 2})
        self.assertEqual(self.send.call_count, 1)

    def test_quiet_hours_within_a_day_and_none(self):
        prefs = PushSettings(quiet_from=time(12, 0), quiet_until=time(13, 0))
        noon = timezone.make_aware(datetime(2026, 12, 15, 12, 30))
        evening = timezone.make_aware(datetime(2026, 12, 15, 18, 0))
        self.assertTrue(push.in_quiet_hours(prefs, noon))
        self.assertFalse(push.in_quiet_hours(prefs, evening))
        self.assertFalse(push.in_quiet_hours(PushSettings(), noon))

    @override_settings(JEEVES_VAPID_PRIVATE_KEY="")
    def test_without_keys_the_job_does_nothing(self):
        self.proposal()
        self.assertEqual(push.run(), {"configured": False})
        self.assertFalse(PushItem.objects.exists())


class DeviceTests(Base):
    def test_a_device_the_push_service_dropped_is_forgotten(self):
        self.send.return_value = webpush.Result(webpush.GONE, 410)
        self.proposal()
        push.run()
        self.assertFalse(PushSubscription.objects.exists())

    def test_a_failure_is_counted_and_never_retried(self):
        self.send.return_value = webpush.Result(webpush.FAILED, 500)
        self.proposal()
        push.run()
        push.run()
        self.assertEqual(self.send.call_count, 1)
        self.device.refresh_from_db()
        self.assertEqual((self.device.failures, self.device.last_error), (1, "500"))

    def test_subscribe_refuses_endpoints_outside_the_push_services(self):
        for endpoint in (
            "https://evil.example.org/push",
            "http://fcm.googleapis.com/fcm/send/x",
            "https://fcm.googleapis.com:8443/x",
            "https://localhost/x",
        ):
            with self.subTest(endpoint), self.assertRaises(push.PushError):
                push.subscribe(self.user, endpoint=endpoint, p256dh=P256DH, auth=AUTH)

    def test_subscribe_labels_the_device_by_code_and_audits(self):
        sub = push.subscribe(
            self.user,
            endpoint="https://web.push.apple.com/QGx",
            p256dh=P256DH,
            auth=AUTH,
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 "
            "Mobile/15E148 Safari/604.1",
        )
        self.assertEqual(sub.label, "iPhone · Safari")
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.push_device_added"))


@override_settings(**VAPID)
class ViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            settings.JEEVES_PRINCIPAL_USERNAME, password="pw"
        )
        self.client.force_login(self.user)

    def test_page_shows_the_public_key_never_the_private_one(self):
        response = self.client.get(reverse("web:push"))
        self.assertContains(response, PUBLIC)
        self.assertNotContains(response, PRIVATE)

    def test_subscribe_and_unsubscribe_this_browser(self):
        body = {"endpoint": ENDPOINT, "keys": {"p256dh": P256DH, "auth": AUTH}}
        response = self.client.post(
            reverse("web:push_subscribe"), json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.json()["ok"], True)
        self.assertEqual(PushSubscription.objects.count(), 1)
        response = self.client.post(
            reverse("web:push_unsubscribe"),
            json.dumps({"endpoint": ENDPOINT}),
            content_type="application/json",
        )
        self.assertEqual(response.json()["removed"], True)
        self.assertFalse(PushSubscription.objects.exists())

    def test_a_bad_subscription_is_a_400_not_a_500(self):
        response = self.client.post(
            reverse("web:push_subscribe"), "nonsense", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_settings_are_validated_by_the_form(self):
        response = self.client.post(reverse("web:push"), {"needs": "on", "quiet_from": "22:00"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "beide Uhrzeiten")
        response = self.client.post(
            reverse("web:push"), {"health": "on", "quiet_from": "21:30", "quiet_until": "06:45"}
        )
        self.assertRedirects(response, reverse("web:push"))
        prefs = PushSettings.objects.get()
        self.assertEqual((prefs.needs, prefs.health, prefs.quiet_from), (False, True, time(21, 30)))

    def test_remove_a_device_from_the_list(self):
        sub = PushSubscription.objects.create(
            on_behalf_of=self.user, endpoint=ENDPOINT, p256dh=P256DH, auth=AUTH
        )
        self.client.post(reverse("web:push_unsubscribe"), {"device": sub.pk})
        self.assertFalse(PushSubscription.objects.exists())

    def test_test_push(self):
        PushSubscription.objects.create(
            on_behalf_of=self.user, endpoint=ENDPOINT, p256dh=P256DH, auth=AUTH
        )
        with mock.patch(
            "jeeves.connections.webpush.send", return_value=webpush.Result(webpush.OK)
        ) as send:
            self.client.post(reverse("web:push_test"))
        self.assertEqual(send.call_count, 1)

    def test_the_service_worker_is_served_from_the_root_and_keeps_clicks_in_the_app(self):
        self.client.logout()
        response = self.client.get("/sw.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/javascript")
        body = response.content.decode()
        self.assertIn("notificationclick", body)
        self.assertIn("self.location.origin", body)


class WebpushTests(SimpleTestCase):
    def test_host_allow_list(self):
        self.assertTrue(webpush.host_allowed("fcm.googleapis.com"))
        self.assertTrue(webpush.host_allowed("web.push.apple.com"))
        self.assertTrue(webpush.host_allowed("updates.push.services.mozilla.com"))
        self.assertFalse(webpush.host_allowed("push.apple.com.evil.org"))
        self.assertFalse(webpush.host_allowed("evilfcm.googleapis.com"))

    def test_keys_must_have_the_right_shape(self):
        with self.assertRaises(webpush.PushRefused):
            webpush.check_subscription(ENDPOINT, "AAAA", AUTH)
        with self.assertRaises(webpush.PushRefused):
            webpush.check_subscription(ENDPOINT, P256DH, "AAAA")
        webpush.check_subscription(ENDPOINT, P256DH, AUTH)

    @override_settings(**VAPID)
    def test_a_real_send_encrypts_and_signs(self):
        """pywebpush builds the request; only the HTTP call is stubbed."""
        response = mock.Mock(status_code=201)
        with mock.patch("requests.post", return_value=response) as post:
            result = webpush.send(ENDPOINT, P256DH, AUTH, {"title": "Jeeves", "body": "x"})
        self.assertEqual(result.status, webpush.OK)
        headers = post.call_args.kwargs["headers"]
        self.assertTrue(headers["Authorization"].startswith("vapid "))
        self.assertEqual(headers["Content-Encoding"], "aes128gcm")
        self.assertNotIn(b"Jeeves", post.call_args.kwargs["data"])

    @override_settings(**VAPID)
    def test_gone_is_reported(self):
        response = mock.Mock(status_code=410, text="")
        with mock.patch("requests.post", return_value=response):
            result = webpush.send(ENDPOINT, P256DH, AUTH, {"title": "x"})
        self.assertEqual(result.status, webpush.GONE)

    def test_schedule_exists(self):
        self.assertEqual(wanted()["jeeves:push"]["func"], "jeeves.orchestration.jobs.send_pushes")
