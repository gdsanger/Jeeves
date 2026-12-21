import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import capabilities


class ManifestTests(SimpleTestCase):
    def test_shipped_catalogue_has_valid_references_and_stable_order(self):
        rows = capabilities.load()
        self.assertIn("track-commitments", [row["id"] for row in rows])
        self.assertEqual(rows, sorted(rows, key=lambda row: row["id"]))
        out = StringIO()
        call_command("list_capabilities", "--check", stdout=out)
        self.assertIn(f"{len(rows)} capabilities OK.", out.getvalue())

    def test_unknown_reference_and_duplicate_id_are_rejected(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "jeeves").mkdir()
            (root / "jeeves/demo.py").touch()
            manifest = root / "config/capabilities.yaml"
            row = (
                "  - id: demo\n    label: Demo\n    description: Demo feature\n"
                "    implementation: [jeeves/demo.py]\n"
            )
            header = "schema_version: 1\ncapabilities:\n"
            manifest.write_text(header + row + "    skills: [typo]\n", encoding="utf-8")
            with self.assertRaisesRegex(capabilities.InvalidCatalogue, "unknown skills"):
                capabilities.load(root)
            manifest.write_text(header + row + row, encoding="utf-8")
            with self.assertRaisesRegex(capabilities.InvalidCatalogue, "duplicate capability id"):
                capabilities.load(root)


class SnapshotTests(TestCase):
    @staticmethod
    def indexed():
        return {r["id"]: r for r in capabilities.snapshot()["capabilities"]}

    @override_settings(JEEVES_WEB_CONNECTION="selected")
    def test_tools_must_share_an_enabled_connection_and_match_classification(self):
        selected = Connection.objects.create(slug="selected", kind="web")
        other = Connection.objects.create(slug="other", kind="web")
        Tool.objects.create(connection=selected, name="web_search", classification="read")
        Tool.objects.create(connection=other, name="fetch_page", classification="read")
        self.assertFalse(self.indexed()["research-web"]["prerequisites_met"])

        fetch = Tool.objects.create(connection=selected, name="fetch_page", classification="write")
        self.assertFalse(self.indexed()["research-web"]["prerequisites_met"])
        fetch.classification = "read"
        fetch.save(update_fields=["classification"])
        self.assertTrue(self.indexed()["research-web"]["prerequisites_met"])
        selected.enabled = False
        selected.save(update_fields=["enabled"])
        self.assertFalse(self.indexed()["research-web"]["prerequisites_met"])

    def test_missing_skill_keeps_its_capability_with_an_explicit_reason(self):
        with patch("jeeves.orchestration.capabilities.valid_skills", return_value=[]):
            row = self.indexed()["suggest-commitments-from-mail"]
        self.assertFalse(row["prerequisites_met"])
        self.assertEqual(row["unmet"], [{"type": "skill", "id": "extract-commitments"}])

    def test_archive_capabilities_are_separate_and_need_their_own_skill(self):
        rows = self.indexed()
        self.assertTrue(rows["archive-business-document"]["prerequisites_met"])
        self.assertTrue(rows["archive-private-document"]["prerequisites_met"])
        with override_settings(JEEVES_SKILLS_DISABLED=["archive-business"]):
            rows = self.indexed()
        self.assertFalse(rows["archive-business-document"]["prerequisites_met"])
        self.assertEqual(
            rows["archive-business-document"]["unmet"],
            [{"type": "skill", "id": "archive-business"}],
        )
        self.assertTrue(rows["archive-private-document"]["prerequisites_met"])

    def test_export_contains_definitions_and_status(self):
        out = StringIO()
        call_command("list_capabilities", stdout=out)
        result = json.loads(out.getvalue())
        self.assertEqual(result["schema_version"], 1)
        rows = {r["id"]: r for r in result["capabilities"]}
        self.assertTrue(rows["search-work"]["prerequisites_met"])
        self.assertFalse(rows["propose-kigis-incoming-invoice"]["prerequisites_met"])
