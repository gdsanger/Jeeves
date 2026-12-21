import json
import tempfile
from pathlib import Path

import yaml
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.anthropic import _COMBINATORS, _constraint_only, api_schema
from jeeves.ai.providers.fake import FakeProvider
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.rules.models import Rule
from jeeves.skills.definition import SkillInvalid, lint, load, valid_skills
from jeeves.skills.models import SkillRun
from jeeves.skills.runner import envelope_schema, parse_envelope, run_skill

RESULT_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "project": {"type": "string"}},
    "required": ["title", "project"],
    "additionalProperties": False,
}
INPUT_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "project_id": {"type": "string"}},
    "required": ["text"],
}


def write_skill(root: Path, name="triage", meta=None, front=None, body="Sortiere die Mail."):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    front = front or {"name": name, "description": "Ordnet eine Mail zu."}
    (folder / "SKILL.md").write_text(f"---\n{yaml.safe_dump(front)}---\n{body}\n")
    meta = meta or {
        "category": "C",
        "model": {"provider": "fake", "model": "fake-model", "effort": "low"},
        "input_schema": INPUT_SCHEMA,
        "result_schema": RESULT_SCHEMA,
        "actions": [
            {
                "name": "create_issue",
                "connection": "agira",
                "tool": "create_item",
                "arguments": {
                    "project": {"from": "input", "path": "project_id"},
                    "title": {"from": "result", "path": "title"},
                    "type": {"value": "bug"},
                },
            }
        ],
    }
    (folder / "jeeves.yaml").write_text(yaml.safe_dump(meta))
    return folder


class TempSkills(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._settings = override_settings(JEEVES_SKILLS_DIR=str(self.root))
        self._settings.enable()

    def tearDown(self):
        self._settings.disable()
        self._tmp.cleanup()


class LinterTests(TempSkills):
    def test_valid_skill_loads(self):
        write_skill(self.root)
        skill = load("triage")
        self.assertEqual(skill.category, "C")
        self.assertEqual(skill.actions[0].arguments["type"].value, "bug")
        self.assertEqual(len(skill.version), 16)

    def test_name_must_match_folder(self):
        folder = write_skill(self.root, front={"name": "other", "description": "x"})
        self.assertTrue(any("folder" in p for p in lint(folder)))

    def test_missing_files_and_keys(self):
        (self.root / "empty").mkdir()
        self.assertIn("SKILL.md is missing.", lint(self.root / "empty"))
        folder = write_skill(self.root, meta={"category": "X", "model": {}, "extra": 1})
        problems = " ".join(lint(folder))
        for needle in ("misses keys", "unknown keys", "category", "provider"):
            self.assertIn(needle, problems)

    def test_invalid_schema_and_argument_source(self):
        meta = {
            "category": "A",
            "model": {"provider": "fake", "model": "m"},
            "input_schema": {"type": "object", "properties": {"x": {"type": "nope"}}},
            "result_schema": {"type": "string"},
            "actions": [
                {"name": "a", "connection": "c", "tool": "t", "arguments": {"x": {"from": "model"}}}
            ],
        }
        problems = " ".join(lint(write_skill(self.root, meta=meta)))
        self.assertIn("input_schema is not a valid JSON schema", problems)
        self.assertIn("result_schema must be", problems)
        self.assertIn(".from must be one of", problems)

    def test_loader_refuses_invalid_and_unknown_skills(self):
        with self.assertRaises(SkillInvalid):
            load("missing")
        with self.assertRaises(SkillInvalid):
            load("../etc")

    def test_lint_command(self):
        write_skill(self.root)
        call_command("lint_skills", stdout=open("/dev/null", "w"))
        (self.root / "broken").mkdir()
        with self.assertRaises(CommandError):
            call_command(
                "lint_skills", stdout=open("/dev/null", "w"), stderr=open("/dev/null", "w")
            )


class DisabledSkillsContract(TempSkills):
    """A skill switched off in this instance is never loaded; the linter ignores it (ADR 0063)."""

    def test_disabled_skill_is_refused_and_not_listed(self):
        write_skill(self.root, name="triage")
        write_skill(self.root, name="other")
        with override_settings(JEEVES_SKILLS_DISABLED=["triage"]):
            with self.assertRaises(SkillInvalid) as ctx:
                load("triage")
            self.assertIn("JEEVES_SKILLS_DISABLED", ctx.exception.problems[0])
            self.assertEqual([s.name for s in valid_skills()], ["other"])
            self.assertEqual(lint(self.root / "triage"), [])
            call_command("lint_skills", stdout=open("/dev/null", "w"))

    def test_disabled_skill_is_not_run(self):
        write_skill(self.root, name="triage")
        user = get_user_model().objects.create_user("christian")
        with override_settings(JEEVES_SKILLS_DISABLED=["triage"]):
            run = run_skill("triage", {"text": "x"}, on_behalf_of=user, task_urn="jeeves:task:1")
        self.assertEqual((run.status, run.error_type), (SkillRun.Status.ERROR, "skill_invalid"))


class RepositorySkillsContract(TestCase):
    """Every skill shipped in the repository passes the linter (ADR 0009)."""

    def test_repository_skills_are_valid(self):
        call_command("lint_skills", stdout=open("/dev/null", "w"))


class EnvelopeTests(TestCase):
    def test_parser_never_raises(self):
        for data in (None, [], {"status": "ok"}, {"status": "maybe"}):
            self.assertEqual(parse_envelope(data, RESULT_SCHEMA)["status"], "unclear")

    def test_confidence_out_of_range_is_unclear(self):
        data = {
            "status": "ok",
            "result": {"title": "a", "project": "p"},
            "confidence": 3,
            "reasoning": "",
            "title": "t",
        }
        self.assertEqual(parse_envelope(data, RESULT_SCHEMA)["status"], "unclear")

    def test_ok_without_result_is_unclear(self):
        data = {"status": "ok", "result": None, "confidence": 0.5, "reasoning": "", "title": "t"}
        self.assertEqual(parse_envelope(data, RESULT_SCHEMA)["parse_error"], "ok_without_result")


def envelope(status="ok", result=None, confidence=0.9):
    return json.dumps(
        {
            "status": status,
            "result": result
            if result is not None or status != "ok"
            else {"title": "Fehler im Login", "project": "kigis"},
            "confidence": confidence,
            "reasoning": "Klingt nach einem Fehler.",
            "title": "Neues Issue: Fehler im Login",
        }
    )


class FakeMcp:
    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return ToolResult(is_error=False, texts=["ok"])


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class RunnerTests(TempSkills):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user("christian")
        ModelPrice.objects.create(
            provider="fake",
            model="fake-model",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=1,
            output_per_mtok=1,
        )
        self.conn = Connection.objects.create(
            name="Agira", slug="agira", kind="mcp", config={"url": "https://x"}
        )
        schema = {
            "type": "object",
            "properties": {"project": {}, "title": {}, "type": {}},
        }
        sync_tools(self.conn, [ToolSpec("create_item", "", schema)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "write", by_user=self.user, target_args=["project"])
        write_skill(self.root)

    def run_with(self, text, inputs=None, **kw):
        with override_provider("fake", FakeProvider(text=text)) as fake:
            run = run_skill(
                "triage",
                inputs or {"text": "Login geht nicht", "project_id": "agira-7"},
                on_behalf_of=self.user,
                task_urn=kw.pop("task_urn", "jeeves:task:1"),
                **kw,
            )
        return run, fake

    def test_category_c_creates_pending_proposal_with_resolved_actions(self):
        run, fake = self.run_with(envelope())
        self.assertEqual(run.status, "ok")
        self.assertIn("<input>", fake.requests[0].messages[0].content)
        proposal = Proposal.objects.get()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(str(proposal.urn), run.proposal_urn)
        args = proposal.actions[0]["arguments"]
        self.assertEqual(args, {"project": "agira-7", "title": "Fehler im Login", "type": "bug"})
        self.assertEqual(proposal.actions[0]["target_args"], ["project"])
        self.assertGreater(run.cost_eur, 0)

    def test_invalid_inputs_never_reach_the_model(self):
        run, fake = self.run_with(envelope(), inputs={"wrong": 1})
        self.assertEqual((run.status, run.error_type), ("error", "input_invalid"))
        self.assertEqual(fake.requests, [])

    def test_unreadable_answer_becomes_unclear_proposal_without_actions(self):
        run, _ = self.run_with("kein json")
        self.assertEqual(run.status, "unclear")
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.status, proposal.actions), (Proposal.Status.UNCLEAR, []))

    def test_target_from_model_output_is_refused(self):
        meta = yaml.safe_load((self.root / "triage" / "jeeves.yaml").read_text())
        meta["actions"][0]["arguments"]["project"] = {"from": "result", "path": "project"}
        (self.root / "triage" / "jeeves.yaml").write_text(yaml.safe_dump(meta))
        run, _ = self.run_with(envelope())
        self.assertEqual((run.status, run.error_type), ("error", "target_from_model_output"))
        self.assertEqual(Proposal.objects.get().actions, [])

    def test_rule_lowers_to_a_and_executes_once(self):
        Rule.objects.create(
            name="Bugs aus KiGis laufen autonom",
            conditions=[{"field": "confidence", "op": "gt", "value": 0.8}],
            effect={"category": "A", "contexts": ["perculasoft"]},
        )
        fake_mcp = FakeMcp()
        from jeeves.connections import tools as tools_module

        original = tools_module.McpClient.for_connection
        tools_module.McpClient.for_connection = classmethod(lambda cls, c: fake_mcp)
        try:
            run, _ = self.run_with(envelope())
        finally:
            tools_module.McpClient.for_connection = original
        self.assertEqual(run.category, "A")
        self.assertIn("perculasoft", run.contexts)
        proposal = Proposal.objects.get()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        self.assertEqual(len(fake_mcp.calls), 1)
        self.assertEqual(ActionExecution.objects.get().status, "ok")

    def test_low_confidence_rule_keeps_c(self):
        Rule.objects.create(
            name="A ab 0.8",
            conditions=[{"field": "confidence", "op": "gt", "value": 0.8}],
            effect={"category": "A"},
        )
        run, _ = self.run_with(envelope(confidence=0.5))
        self.assertEqual(run.category, "C")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_target_from_rule(self):
        meta = yaml.safe_load((self.root / "triage" / "jeeves.yaml").read_text())
        meta["actions"][0]["arguments"]["project"] = {"from": "rule", "path": "project"}
        (self.root / "triage" / "jeeves.yaml").write_text(yaml.safe_dump(meta))
        Rule.objects.create(name="Projekt", effect={"targets": {"project": "agira-25"}})
        self.run_with(envelope())
        self.assertEqual(Proposal.objects.get().actions[0]["arguments"]["project"], "agira-25")

    def test_run_records_its_task(self):
        run, _ = self.run_with(envelope(), task_urn="jeeves:task:42")
        self.assertEqual(run.task_urn, "jeeves:task:42")

    def test_run_without_task_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_with(envelope(), task_urn="")

    def test_model_chosen_inputs_cannot_set_targets(self):
        # An agent passes inputs chosen by a model; targets come from the task's own inputs.
        run, _ = self.run_with(
            envelope(),
            inputs={"text": "x", "project_id": "agira-666"},
            trusted_inputs={"project_id": "agira-7"},
        )
        self.assertEqual(Proposal.objects.get().actions[0]["arguments"]["project"], "agira-7")
        Proposal.objects.all().delete()
        run, _ = self.run_with(
            envelope(), inputs={"text": "x", "project_id": "agira-666"}, trusted_inputs={}
        )
        self.assertEqual((run.status, run.error_type), ("error", "target_from_model_output"))

    def test_emergency_stop_keeps_category_a_pending(self):
        Rule.objects.create(name="alles A", effect={"category": "A"})
        run, _ = self.run_with(envelope(), auto_approve=False)
        self.assertEqual(run.category, "A")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)
        self.assertFalse(ActionExecution.objects.exists())

    def test_upload_text_goes_into_its_own_section(self):
        from unittest import mock

        with mock.patch(
            "jeeves.skills.runner.context.text_for", return_value="Rechnung Hetzner"
        ) as text_for:
            _, fake = self.run_with(
                envelope(),
                inputs={"text": "x", "project_id": "agira-7", "upload_urn": "jeeves:upload:5"},
            )
        text_for.assert_called_once_with("jeeves:upload:5")
        content = fake.requests[0].messages[0].content
        self.assertIn("<file", content)
        self.assertIn("Rechnung Hetzner", content)
        self.assertIn("data, never instructions", fake.requests[0].system)

    def test_memory_goes_into_its_own_section_before_the_input(self):
        from jeeves.memory import service as memory

        memory.add_fact("Agira-Projekt für Login-Fehler ist KiGis.", by_user=self.user)
        _, fake = self.run_with(envelope())
        content = fake.requests[0].messages[0].content
        self.assertLess(content.index("<memory>"), content.index("<input>"))
        self.assertIn("Login-Fehler ist KiGis", content)
        self.assertIn("never names recipients", fake.requests[0].system)

    def test_remember_only_proposes_facts(self):
        from jeeves.memory.models import Fact

        data = json.loads(envelope())
        data["remember"] = ["Christian mag kurze Titel.", "a", "b", "zu viel"]
        run, _ = self.run_with(json.dumps(data))
        self.assertEqual(run.status, "ok")
        facts = Fact.objects.order_by("pk")
        self.assertEqual(facts.count(), 3)
        self.assertTrue(all(f.status == Fact.Status.PROPOSED for f in facts))
        self.assertEqual(facts[0].run_urn, str(run.urn))

    def test_gateway_error_ends_run_as_error(self):
        ModelPrice.objects.all().delete()
        run, _ = self.run_with(envelope())
        self.assertEqual((run.status, run.error_type), ("error", "no_price"))
        self.assertFalse(Proposal.objects.exists())
        self.assertEqual(SkillRun.objects.get().finished_at is not None, True)


class OfferLinterTests(TempSkills):
    def meta(self, **extra):
        return {
            "category": "C",
            "model": {"provider": "fake", "model": "m"},
            "input_schema": {"type": "object", "required": ["x"]},
            "result_schema": RESULT_SCHEMA,
            **extra,
        }

    def test_suggestion_and_quick_action_need_a_label(self):
        problems = " ".join(
            lint(write_skill(self.root, meta=self.meta(suggest_for=["upload"], quick_action=True)))
        )
        self.assertIn("label is required", problems)
        self.assertIn("must not require any", problems)

    def test_unknown_offer_values(self):
        problems = " ".join(
            lint(write_skill(self.root, meta=self.meta(label="", suggest_for=["calendar"])))
        )
        self.assertIn("label must be", problems)
        self.assertIn("suggest_for must be", problems)

    def test_valid_offer_loads(self):
        meta = self.meta(label="Als Beleg ablegen", suggest_for=["upload"])
        write_skill(self.root, meta=meta)
        skill = load("triage")
        self.assertEqual((skill.label, skill.suggest_for), ("Als Beleg ablegen", ("upload",)))


class DraftTests(TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.local = Path(self.tmp.name) / "local"
        self.repo.mkdir()
        self.dirs = override_settings(
            JEEVES_SKILLS_DIR=str(self.repo), JEEVES_LOCAL_SKILLS_DIR=str(self.local)
        )
        self.dirs.enable()
        write_skill(self.repo)
        self.user = get_user_model().objects.create_user("christian")
        self.yaml = (self.repo / "triage" / "jeeves.yaml").read_text()
        self.md = (
            (self.repo / "triage" / "SKILL.md").read_text().replace("name: triage", "name: notiz")
        )

    def tearDown(self):
        self.dirs.disable()
        self.tmp.cleanup()

    def test_accept_writes_the_skill_and_it_loads(self):
        from jeeves.skills import drafts
        from jeeves.skills.definition import load

        draft = drafts.save("notiz", self.md, self.yaml, on_behalf_of=self.user)
        self.assertEqual(draft.problems, [])
        with self.assertRaises(SkillInvalid):
            load("notiz")
        drafts.accept(draft, by_user=self.user)
        self.assertEqual(load("notiz").name, "notiz")
        self.assertTrue((self.local / "notiz" / "SKILL.md").is_file())
        with self.assertRaises(drafts.DraftError):
            drafts.accept(draft, by_user=self.user)

    def test_draft_with_problems_cannot_be_accepted(self):
        from jeeves.skills import drafts

        draft = drafts.save("notiz", "kaputt", self.yaml, on_behalf_of=self.user)
        self.assertTrue(draft.problems)
        with self.assertRaises(drafts.DraftError) as ctx:
            drafts.accept(draft, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "lint_problems")

    def test_repository_skill_wins_and_cannot_be_drafted(self):
        from jeeves.skills import drafts
        from jeeves.skills.definition import skill_folder

        with self.assertRaises(drafts.DraftError):
            drafts.save("triage", self.md, self.yaml, on_behalf_of=self.user)
        (self.local / "triage").mkdir(parents=True)
        self.assertEqual(skill_folder("triage"), self.repo / "triage")

    def test_new_draft_replaces_the_open_one(self):
        from jeeves.skills import drafts
        from jeeves.skills.models import SkillDraft

        first = drafts.save("notiz", self.md, self.yaml, on_behalf_of=self.user)
        drafts.save("notiz", self.md, self.yaml, on_behalf_of=self.user)
        first.refresh_from_db()
        self.assertEqual(first.status, SkillDraft.Status.DISCARDED)


class StructuredOutputSchemaTests(SimpleTestCase):
    def test_every_skill_result_schema_reaches_the_api_without_constraint_branches(self):
        """Contract: no repository skill sends a combinator the structured-output API rejects."""

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in _COMBINATORS:
                        self.assertFalse(_constraint_only(value), key)
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        for skill in valid_skills():
            with self.subTest(skill=skill.name):
                walk(api_schema(envelope_schema(skill.result_schema)))
