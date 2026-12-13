"""Error reports carry metadata only (ADR 0039)."""

import logging

import sentry_sdk
from django.test import SimpleTestCase
from sentry_sdk.transport import Transport

from config.sentry import (
    drop_breadcrumb,
    init_sentry,
    scrub_event,
    sentry_options,
)

FAKE_DSN = "https://public@o0.ingest.sentry.io/1"


class CapturingTransport(Transport):
    events: list = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            payload = item.get_event()
            if payload is not None:
                CapturingTransport.events.append(payload)


class InitTests(SimpleTestCase):
    def test_without_dsn_nothing_is_initialised(self):
        self.assertFalse(
            init_sentry("", environment="production", release="", traces_sample_rate=0.0)
        )

    def test_unknown_revision_is_no_release(self):
        options = sentry_options(environment="x", release="unknown", traces_sample_rate=0.0)
        self.assertIsNone(options["release"])
        options = sentry_options(environment="x", release="abc123", traces_sample_rate=0.0)
        self.assertEqual(options["release"], "abc123")


class ScrubTests(SimpleTestCase):
    def test_request_payload_user_and_frame_variables_are_removed(self):
        event = {
            "request": {
                "url": "https://jeeves.example/inbox/",
                "data": "mail body",
                "cookies": {"sessionid": "x"},
                "query_string": "code=secret",
                "headers": {"Authorization": "Bearer x", "User-Agent": "ua"},
            },
            "user": {"username": "christian"},
            "exception": {
                "values": [{"stacktrace": {"frames": [{"function": "f", "vars": {"p": "x"}}]}}]
            },
            "threads": {"values": [{"stacktrace": {"frames": [{"vars": {"p": "x"}}]}}]},
        }
        scrubbed = scrub_event(event)
        self.assertEqual(
            scrubbed["request"],
            {"url": "https://jeeves.example/inbox/", "headers": {"User-Agent": "ua"}},
        )
        self.assertNotIn("user", scrubbed)
        self.assertNotIn("vars", scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0])
        self.assertNotIn("vars", scrubbed["threads"]["values"][0]["stacktrace"]["frames"][0])

    def test_http_and_subprocess_breadcrumbs_are_dropped(self):
        self.assertIsNone(drop_breadcrumb({"category": "httplib", "data": {"url": "x"}}))
        self.assertIsNone(drop_breadcrumb({"category": "subprocess"}))
        crumb = {"category": "jeeves.orchestration", "message": "task started"}
        self.assertEqual(drop_breadcrumb(crumb), crumb)

    def test_failed_django_q_tasks_are_grouped_by_function(self):
        for task_name in ("alpha-bravo", "charlie-delta"):
            event = {
                "logger": "django-q",
                "logentry": {
                    "message": f"Failed 'jeeves.orchestration.tasks.run' ({task_name}) - boom : tb"
                },
            }
            self.assertEqual(
                scrub_event(event)["fingerprint"],
                ["django-q-task-failed", "jeeves.orchestration.tasks.run"],
            )

    def test_other_log_events_keep_default_grouping(self):
        event = {"logger": "jeeves", "logentry": {"message": "Failed 'x'"}}
        self.assertNotIn("fingerprint", scrub_event(event))


class SdkEndToEndTests(SimpleTestCase):
    """Through the real SDK: a captured exception leaves without frame variables."""

    def setUp(self):
        CapturingTransport.events = []
        sentry_sdk.init(
            dsn=FAKE_DSN,
            transport=CapturingTransport,
            **sentry_options(environment="test", release="test", traces_sample_rate=0.0),
        )

    def tearDown(self):
        sentry_sdk.get_client().close()
        sentry_sdk.init()

    def test_exception_event_has_no_local_variables_and_no_user(self):
        # Built at runtime so that the value is not also in the source context lines.
        prompt = "-".join(["Bitte fasse diese", "vertrauliche", "Mail zusammen"])  # noqa: F841
        try:
            raise ValueError("model call failed")
        except ValueError:
            sentry_sdk.capture_exception()
        sentry_sdk.flush()
        self.assertEqual(len(CapturingTransport.events), 1)
        event = CapturingTransport.events[0]
        self.assertNotIn("user", event)
        for value in event["exception"]["values"]:
            for frame in value["stacktrace"]["frames"]:
                self.assertNotIn("vars", frame)
        self.assertNotIn("diese-vertrauliche", repr(event))

    def test_error_log_records_become_events(self):
        logging.getLogger("django-q").error("Failed 'jeeves.x.y' (abc) - boom : tb")
        sentry_sdk.flush()
        self.assertEqual(len(CapturingTransport.events), 1)
        self.assertEqual(
            CapturingTransport.events[0]["fingerprint"], ["django-q-task-failed", "jeeves.x.y"]
        )


class SentryCheckCommandTests(SimpleTestCase):
    def test_refuses_without_dsn(self):
        from django.core.management import CommandError, call_command

        with self.assertRaises(CommandError):
            call_command("sentry_check")
