import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.connections import webpush
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import McpClient, McpError, ToolResult, resolve_url
from jeeves.connections.models import Connection, Tool
from jeeves.context.models import Source
from jeeves.orchestration import briefing, health, house, notices, push
from jeeves.orchestration.models import EnergyReport, Notice, PushItem, PushSubscription
from jeeves.orchestration.schedules import wanted

PROBLEMS = next(w for w in notices.WATCHES if w.source == "house")
UPDATES = next(w for w in notices.WATCHES if w.source == "house-updates")
TOOLS = ("ha_search", "ha_get_state", "ha_get_history")


def ago(**delta) -> str:
    return (timezone.now() - timedelta(**delta)).isoformat()


def result(value: dict) -> ToolResult:
    return ToolResult(is_error=False, texts=[json.dumps(value)], structured=None)


def entity(entity_id, name="", state="on"):
    return {"entity_id": entity_id, "friendly_name": name or entity_id, "state": state}


def record(entity_id, state="on", *, since=None, **attributes):
    return {
        "entity_id": entity_id,
        "state": state,
        "attributes": attributes,
        "last_changed": since or ago(hours=1),
    }


class FakeHA:
    """Answers like ha-mcp: ``ha_search`` flat, ``ha_get_state`` wrapped in ``data``."""

    def __init__(self, *, on=(), updates=(), records=(), statistics=None, fail=()):
        self.on, self.updates = list(on), list(updates)
        self.records = {r["entity_id"]: r for r in records}
        self.statistics, self.fail, self.calls = statistics, set(fail), []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name in self.fail:
            raise McpError("down", error_type="ConnectError")
        if name == "ha_search":
            listed = self.on if arguments["domain_filter"] == "binary_sensor" else self.updates
            return result({"success": True, "entities": listed, "has_more": False})
        if name == "ha_get_state":
            found = {e: self.records[e] for e in arguments["entity_id"] if e in self.records}
            return result({"data": {"success": True, "states": found}, "metadata": {}})
        if name == "ha_get_history":
            return result({"data": {"success": True, "entities": self.statistics or []}})
        raise AssertionError(name)


class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(settings.JEEVES_PRINCIPAL_USERNAME)
        self.conn = Connection.objects.create(
            name="Home Assistant",
            slug="homeassistant",
            kind="mcp",
            config={
                "url": "https://ha.example.org/api/webhook/{secret}",
                "ha_url": "https://ha.example.org",
                "backup_entity": "event.backup_automatisches_backup",
            },
        )
        sync_tools(self.conn, [ToolSpec(name) for name in TOOLS], on_behalf_of=self.user)
        for name in TOOLS:
            self.classify(name)

    def classify(self, name, value="read"):
        classify_tool(Tool.objects.get(connection=self.conn, name=name), value, by_user=self.user)

    def poll(self, fake, watch=PROBLEMS):
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            return notices.poll_watch(watch, on_behalf_of=self.user)


def backup_ok():
    return record("event.backup_automatisches_backup", ago(hours=3), event_type="completed")


class ProblemTests(Base):
    def test_a_problem_sensor_that_is_on_becomes_a_notice_with_a_link(self):
        fake = FakeHA(
            on=[entity("binary_sensor.heizung_uberstrom"), entity("binary_sensor.fritz_wan")],
            records=[
                record(
                    "binary_sensor.heizung_uberstrom",
                    device_class="problem",
                    friendly_name="Heizung Überstrom",
                ),
                record("binary_sensor.fritz_wan", device_class="connectivity"),
                backup_ok(),
            ],
        )
        self.assertEqual(self.poll(fake), (1, 0))
        notice = Notice.objects.get(source="house")
        self.assertEqual(notice.title, "Heizung Überstrom")
        self.assertEqual(notice.reason, "Störung gemeldet")
        self.assertEqual(
            notice.url, "https://ha.example.org/history?entity_id=binary_sensor.heizung_uberstrom"
        )
        self.assertIn(notice, notices.open_notices(self.user))
        self.assertEqual([c[0] for c in fake.calls], ["ha_search", "ha_get_state"])
        self.assertEqual(fake.calls[0][1]["state_filter"], "on")

    def test_a_short_spike_is_not_a_notice_but_an_open_one_survives_a_restart(self):
        on = [entity("binary_sensor.plug_overpowering")]
        young = record(
            "binary_sensor.plug_overpowering", since=ago(minutes=2), device_class="problem"
        )
        self.assertEqual(self.poll(FakeHA(on=on, records=[young, backup_ok()])), (0, 0))
        old = record(
            "binary_sensor.plug_overpowering", since=ago(minutes=30), device_class="problem"
        )
        self.assertEqual(self.poll(FakeHA(on=on, records=[old, backup_ok()])), (1, 0))
        # Home Assistant restarted: last_changed is fresh, the notice stays open.
        self.assertEqual(self.poll(FakeHA(on=on, records=[young, backup_ok()])), (0, 0))
        self.assertTrue(Notice.objects.get(source="house").is_open)

    def test_the_notice_resolves_when_the_sensor_is_off_again(self):
        on = [entity("binary_sensor.papierstau")]
        rec = record("binary_sensor.papierstau", device_class="problem")
        self.poll(FakeHA(on=on, records=[rec, backup_ok()]))
        self.assertEqual(self.poll(FakeHA(on=[], records=[backup_ok()])), (0, 1))

    def test_a_failed_read_keeps_the_notices(self):
        on = [entity("binary_sensor.papierstau")]
        self.poll(
            FakeHA(
                on=on,
                records=[record("binary_sensor.papierstau", device_class="problem"), backup_ok()],
            )
        )
        self.assertIsNone(self.poll(FakeHA(fail={"ha_get_state"}, on=[])))
        self.assertIsNone(self.poll(FakeHA(fail={"ha_search"})))
        self.assertTrue(Notice.objects.get(source="house").is_open)

    def test_ignored_entities_stay_out(self):
        self.conn.config["ignore"] = ["binary_sensor.rpi_power_status"]
        self.conn.save()
        fake = FakeHA(
            on=[entity("binary_sensor.rpi_power_status")],
            records=[record("binary_sensor.rpi_power_status", device_class="problem"), backup_ok()],
        )
        self.assertEqual(self.poll(fake), (0, 0))

    def test_a_failed_or_old_backup_is_a_notice(self):
        failed = record(
            "event.backup_automatisches_backup",
            ago(hours=1),
            event_type="failed",
            failed_reason="upload_failed",
        )
        self.poll(FakeHA(records=[failed]))
        notice = Notice.objects.get(source="house")
        self.assertEqual((notice.key, notice.reason), ("backup:failed", "upload_failed"))
        stale = record("event.backup_automatisches_backup", ago(days=4), event_type="completed")
        self.poll(FakeHA(records=[stale]))
        self.assertEqual(
            list(
                Notice.objects.filter(source="house", resolved_at=None).values_list(
                    "key", flat=True
                )
            ),
            ["backup:stale"],
        )

    def test_without_a_backup_entity_nothing_is_checked(self):
        self.conn.config.pop("backup_entity")
        self.conn.save()
        fake = FakeHA()
        self.assertEqual(self.poll(fake), (0, 0))
        self.assertEqual([c[0] for c in fake.calls], ["ha_search"])

    def test_every_tool_must_be_classified_as_read(self):
        self.classify("ha_get_state", "write")
        fake = FakeHA(on=[entity("binary_sensor.x")])
        self.assertIsNone(self.poll(fake))
        self.assertEqual(fake.calls, [])
        finding = next(f for f in health.check_watches() if f.key == "watch:house")
        self.assertIn("ha_get_state", finding.reason)


class UpdateTests(Base):
    def test_updates_are_a_board_watch_with_versions(self):
        fake = FakeHA(
            updates=[entity("update.heizung_firmware", "Heizung Firmware")],
            records=[
                record(
                    "update.heizung_firmware",
                    installed_version="1.4",
                    latest_version="1.5",
                    friendly_name="Heizung Firmware",
                )
            ],
        )
        self.assertEqual(self.poll(fake, UPDATES), (1, 0))
        notice = Notice.objects.get(source="house-updates")
        self.assertEqual(notice.detail, "1.4 → 1.5")
        self.assertIn("house-updates", notices.BOARD_SOURCES)
        self.assertNotIn(notice, notices.open_notices(self.user))

    def update_notice(self, *, days, security=False):
        notice = Notice.objects.create(
            source="house-updates",
            key="update:update.shelly_firmware:2.1.1",
            title="Shelly Firmware",
            reason="Update verfügbar",
            detail="2.0.0 → 2.1.1",
            data={"entity_id": "update.shelly_firmware", "security": security},
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        Notice.objects.filter(pk=notice.pk).update(
            first_seen_at=timezone.now() - timedelta(days=days)
        )
        return notice

    def test_a_security_update_is_marked_from_the_vendors_words(self):
        fake = FakeHA(
            updates=[entity("update.shelly_firmware")],
            records=[
                record(
                    "update.shelly_firmware",
                    installed_version="2.0.0",
                    latest_version="2.1.1",
                    release_summary="Fixes CVE-2026-1234 and other security issues",
                )
            ],
        )
        self.poll(fake, UPDATES)
        notice = Notice.objects.get(source="house-updates")
        self.assertTrue(notice.data["security"])
        self.assertEqual(notice.reason, "Sicherheitsupdate")

    def test_a_fresh_update_stays_off_braucht_dich(self):
        self.update_notice(days=3)
        self.poll(FakeHA(records=[backup_ok()]))
        self.assertFalse(Notice.objects.filter(source="house").exists())

    def test_an_old_or_security_update_needs_the_person_and_resolves_with_it(self):
        waiting = self.update_notice(days=15)
        self.poll(FakeHA(records=[backup_ok()]))
        notice = Notice.objects.get(source="house")
        self.assertEqual(notice.reason, "Update wartet seit 15 Tagen")
        self.assertEqual(notice.data["kind"], "update")
        self.assertIn(notice, notices.open_notices(self.user))
        # Installed: the board notice resolves, and with it the one under "Braucht dich".
        waiting.resolved_at = timezone.now()
        waiting.save()
        self.poll(FakeHA(records=[backup_ok()]))
        notice.refresh_from_db()
        self.assertIsNotNone(notice.resolved_at)
        Notice.objects.all().delete()
        self.update_notice(days=0, security=True)
        self.poll(FakeHA(records=[backup_ok()]))
        self.assertEqual(Notice.objects.get(source="house").reason, "Sicherheitsupdate")

    def test_the_waiting_time_is_configurable(self):
        self.conn.config["update_max_days"] = 30
        self.conn.save()
        self.update_notice(days=15)
        self.poll(FakeHA(records=[backup_ok()]))
        self.assertFalse(Notice.objects.filter(source="house").exists())


class PayloadTests(TestCase):
    def test_structured_and_wrapped_answers_are_read(self):
        self.assertEqual(
            house.payload(ToolResult(False, [], {"result": {"data": {"states": {}}}})),
            {"states": {}},
        )
        self.assertEqual(house.payload(ToolResult(False, ["nope"], None)), {})


class SecretPathTests(TestCase):
    def conn(self, url, **config):
        return Connection(name="HA", slug="ha", kind="mcp", config={"url": url, **config})

    def test_the_secret_fills_the_placeholder_and_no_header_is_sent(self):
        conn = self.conn("http://ha.local:9583/{secret}/readonly/catalog/full")
        self.assertEqual(
            resolve_url(conn, "private_abc12345"),
            ("http://ha.local:9583/private_abc12345/readonly/catalog/full", True),
        )
        self.assertEqual(resolve_url(self.conn("https://x/mcp"), "t"), ("https://x/mcp", False))

    def test_only_a_plain_path_segment_is_accepted(self):
        with self.assertRaises(McpError):
            resolve_url(self.conn("https://x/{secret}"), "../admin?x=1")
        with self.assertRaises(McpError):
            resolve_url(self.conn("https://x/{secret}", auth="oauth"), "private_abc12345")

    def test_the_secret_is_cut_from_error_messages(self):
        def broken():
            raise RuntimeError("Connect failed: https://x/private_abc12345/mcp")

        client = McpClient(broken, redact="private_abc12345")
        with self.assertRaises(McpError) as ctx:
            client.list_tools()
        self.assertNotIn("private_abc12345", str(ctx.exception))


def month_ms(day: date) -> int:
    local = timezone.make_aware(datetime(day.year, day.month, 1))
    return int(local.timestamp() * 1000)


def statistics(rows_in: dict, rows_out: dict, unit="kWh"):
    def series(entity_id, rows):
        return {
            "entity_id": entity_id,
            "unit_of_measurement": unit,
            "statistics": [{"start": month_ms(m), "change": v} for m, v in rows.items()],
        }

    return [series("sensor.bezug", rows_in), series("sensor.einspeisung", rows_out)]


class EnergyTests(Base):
    def setUp(self):
        super().setUp()
        self.conn.config["energy"] = {
            "import": "sensor.bezug",
            "export": "sensor.einspeisung",
            "price_import": "input_number.strompreis_bezug",
            "price_export": "input_number.einspeiseverguetung",
        }
        self.conn.save()
        self.month = house.add_months(house.month_start(timezone.localdate()), -1)
        self.prices = [
            record("input_number.strompreis_bezug", "0.3412", unit_of_measurement="€/kWh"),
            record("input_number.einspeiseverguetung", "8.2", unit_of_measurement="ct/kWh"),
        ]

    def fake(self, unit="kWh"):
        previous = house.add_months(self.month, -1)
        last_year = house.add_months(self.month, -12)
        return FakeHA(
            records=self.prices,
            statistics=statistics(
                {last_year: 610.0, previous: 703.55, self.month: 387.6},
                {previous: 12.19, self.month: 0.67},
                unit,
            ),
        )

    def build(self, fake):
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            return house.build(self.month, user=self.user)

    def test_report_is_priced_compared_and_kept_private_in_the_context(self):
        fake = self.fake()
        report = self.build(fake)
        self.assertEqual(report.import_kwh, Decimal("387.600"))
        self.assertEqual(report.export_kwh, Decimal("0.670"))
        self.assertEqual(report.cost, Decimal("132.25"))  # 387.6 × 0.3412
        self.assertEqual(report.price_export, Decimal("0.0820"))
        self.assertEqual(report.credit, Decimal("0.05"))
        self.assertEqual(report.balance, Decimal("132.20"))
        self.assertEqual(report.previous_month["import"], Decimal("703.550"))
        self.assertEqual(report.last_year["import"], Decimal("610.000"))
        source = Source.objects.get(urn=str(report.urn))
        self.assertEqual((source.kind, source.contexts), ("energy", ["privat"]))
        name, arguments = fake.calls[0]
        self.assertEqual(
            (name, arguments["source"], arguments["period"]),
            ("ha_get_history", "statistics", "month"),
        )

    def test_watt_hours_are_converted(self):
        self.assertEqual(self.build(self.fake("Wh")).import_kwh, Decimal("0.388"))

    def test_a_month_without_statistics_or_still_running_is_refused(self):
        with self.assertRaises(house.EnergyError) as ctx:
            self.build(FakeHA(records=self.prices, statistics=[]))
        self.assertEqual(ctx.exception.reason, "no_statistics")
        with self.assertRaises(house.EnergyError) as ctx:
            house.build(timezone.localdate(), user=self.user)
        self.assertEqual(ctx.exception.reason, "month_not_over")

    def test_the_schedule_builds_last_month_once(self):
        self.assertEqual(
            wanted()["jeeves:energy"]["func"], "jeeves.orchestration.jobs.build_energy_report"
        )
        fake = self.fake()
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            self.assertEqual(len(house.run_energy()), 1)
            self.assertEqual(house.run_energy(), [])
        self.assertEqual(EnergyReport.objects.count(), 1)
        self.assertEqual(len([c for c in fake.calls if c[0] == "ha_get_history"]), 1)

    def stored(self, month):
        return EnergyReport.objects.create(
            on_behalf_of=self.user, month=month, import_kwh=1, created_at=timezone.now()
        )

    def test_the_schedule_fills_a_missing_month_between_reports(self):
        # Reports exist for the last month and three months back (e.g. built by click); the
        # two months between are missing. One has statistics, the other has none.
        gap, empty = house.add_months(self.month, -1), house.add_months(self.month, -2)
        self.stored(self.month)
        self.stored(house.add_months(self.month, -3))
        fake = self.fake()  # statistics for self.month, gap and last year only
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            built = house.run_energy()
        self.assertEqual([r.month for r in built], [gap])
        self.assertEqual(built[0].import_kwh, Decimal("703.550"))
        self.assertFalse(EnergyReport.objects.filter(month=empty).exists())
        # Months before the oldest report are never chased.
        self.assertEqual(house.missing_months(self.user, self.month), [empty])

    def test_a_failed_read_stops_the_fill_until_the_next_hour(self):
        self.stored(house.add_months(self.month, -3))
        fake = FakeHA(records=self.prices, fail={"ha_get_history"})
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            self.assertEqual(house.run_energy(), [])
        self.assertEqual(len([c for c in fake.calls if c[0] == "ha_get_history"]), 1)

    def test_nothing_runs_without_a_meter_or_before_one_on_the_first(self):
        self.conn.config.pop("energy")
        self.conn.save()
        self.assertEqual(house.run_energy(), [])
        first = timezone.make_aware(datetime(2026, 12, 1, 0, 30))
        self.assertIsNone(house.due_month(first))
        self.assertEqual(house.due_month(first + timedelta(hours=1)), date(2026, 11, 1))


class ShownTests(Base):
    def problem(self):
        return Notice.objects.create(
            source="house",
            key="entity:binary_sensor.papierstau",
            title="MFC-L3770CDW Papierstau",
            reason="Störung gemeldet",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )

    def test_briefing_lists_the_house_on_its_own(self):
        self.problem()
        Notice.objects.create(
            source="house-updates",
            key="u",
            title="Heizung Firmware",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        content = briefing.compose(self.user)
        self.assertEqual(content["needs"]["notices"], 0)
        self.assertEqual(content["house"]["problem_count"], 1)
        self.assertEqual(content["house"]["updates"], 1)
        text = briefing.text(content)
        self.assertIn("Haus", text)
        self.assertIn("MFC-L3770CDW Papierstau: Störung gemeldet", text)
        self.assertIn("1 Update verfügbar", text)

    def test_push_has_its_own_kind_and_never_names_the_device(self):
        prefs = push.settings_for(self.user)
        prefs.quiet_from = prefs.quiet_until = None
        prefs.baseline_at = timezone.now()
        prefs.save()
        PushSubscription.objects.create(
            on_behalf_of=self.user,
            endpoint="https://fcm.googleapis.com/fcm/send/x",
            p256dh="p",
            auth="a",
            label="iPhone",
        )
        self.problem()
        with (
            mock.patch("jeeves.orchestration.push.webpush.configured", return_value=True),
            mock.patch(
                "jeeves.connections.webpush.send", return_value=webpush.Result(webpush.OK, 201)
            ) as send,
        ):
            self.assertEqual(push.run(), {"house": 1})
        payload = send.call_args.args[3]
        self.assertEqual(payload["title"], "Haus")
        self.assertEqual(payload["body"], "Im Haus meldet sich eine Störung.")
        self.assertNotIn("Papierstau", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(PushItem.objects.get().kind, "house")

    def test_a_waiting_update_is_pushed_as_an_update(self):
        prefs = push.settings_for(self.user)
        prefs.quiet_from = prefs.quiet_until = None
        prefs.baseline_at = timezone.now()
        prefs.save()
        PushSubscription.objects.create(
            on_behalf_of=self.user,
            endpoint="https://fcm.googleapis.com/fcm/send/x",
            p256dh="p",
            auth="a",
            label="iPhone",
        )
        Notice.objects.create(
            source="house",
            key="update:update.shelly_firmware:2.1.1",
            title="Shelly Firmware",
            reason="Sicherheitsupdate",
            data={"kind": "update"},
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        with (
            mock.patch("jeeves.orchestration.push.webpush.configured", return_value=True),
            mock.patch(
                "jeeves.connections.webpush.send", return_value=webpush.Result(webpush.OK, 201)
            ) as send,
        ):
            push.run()
        payload = send.call_args.args[3]
        self.assertEqual(payload["body"], "Im Haus wartet ein Update auf dich.")
        self.assertNotIn("Shelly", json.dumps(payload, ensure_ascii=False))

    def test_house_page_stacks_the_energy_table_on_a_phone(self):
        self.conn.config["energy"] = {"import": "sensor.bezug"}
        self.conn.save()
        EnergyReport.objects.create(
            on_behalf_of=self.user,
            month=date(2026, 10, 1),
            import_kwh=676,
            cost=Decimal("230.71"),
            created_at=timezone.now(),
        )
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:house"))
        self.assertContains(page, 'class="stack-table"')
        self.assertContains(page, 'data-label="Kosten" class="num">230,71 €')

    def test_house_page_and_hiding_a_problem(self):
        self.client.force_login(self.user)
        notice = self.problem()
        page = self.client.get(reverse("web:house"))
        self.assertContains(page, "MFC-L3770CDW Papierstau")
        self.assertContains(page, "Bericht erstellen", count=0)  # no meter configured
        self.client.post(reverse("web:notice_discard", args=[notice.pk]))
        notice.refresh_from_db()
        self.assertIsNotNone(notice.dismissed_at)

    def test_a_report_can_be_built_by_click(self):
        self.conn.config["energy"] = {"import": "sensor.bezug"}
        self.conn.save()
        self.client.force_login(self.user)
        month = house.add_months(house.month_start(timezone.localdate()), -1)
        fake = FakeHA(
            statistics=[
                {
                    "entity_id": "sensor.bezug",
                    "unit_of_measurement": "kWh",
                    "statistics": [{"start": month_ms(month), "change": 100}],
                }
            ]
        )
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            self.client.post(reverse("web:house_energy"), {"month": f"{month:%Y-%m}"})
        report = EnergyReport.objects.get()
        self.assertIsNone(report.cost)
        self.assertContains(self.client.get(reverse("web:house")), "100 kWh")
