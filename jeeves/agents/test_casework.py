"""The case worker's case file and limits (ADR 0101)."""

import json
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from jeeves.agents import casework, runner
from jeeves.agents.definition import lint, load
from jeeves.agents.models import AgentRun
from jeeves.agents.tests import SequenceProvider, TempDefinitions, write_agent
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.models import Connection, Tool
from jeeves.skills.models import SkillRun
from jeeves.skills.tests import envelope

CASE_META = {
    "model": {"provider": "fake", "model": "fake-model", "effort": "low"},
    "skills": ["triage"],
    "case_file": True,
    "limits": {"max_steps": 8},
}

PHISHING = {
    "key": "H1",
    "statement": "Die Mail ist Phishing.",
    "status": "open",
    "confidence": "medium",
    "evidence": "Absender passt nicht zur Marke.",
}


def decision(action="search_context", **fields):
    data = {
        "action": action,
        "skill": "",
        "inputs_json": "",
        "query": "",
        "source_urn": "",
        "hypotheses": [PHISHING],
        "finding": "",
        "last_step_useful": "n/a",
        "outcome": "",
        "status": "ok",
        "summary": "",
        "reasoning": "prüfen",
    }
    data.update(fields)
    return json.dumps(data)


def search(query="Absender früher", useful="n/a", finding="", **fields):
    return decision(query=query, last_step_useful=useful, finding=finding, **fields)


def done(outcome="solved", useful="yes", status="ok", **fields):
    return decision(
        "finish",
        outcome=outcome,
        status=status,
        last_step_useful=useful,
        finding="Bestätigt.",
        summary="Phishing, Mail in den Papierkorb vorgeschlagen.",
        **fields,
    )


class CaseLinterTests(TempDefinitions):
    def test_case_file_flag_is_loaded(self):
        write_agent(self.root / "agents", name="case-worker", meta=CASE_META)
        self.assertTrue(load("case-worker").case_file)

    def test_case_file_must_be_a_bool(self):
        meta = {**CASE_META, "case_file": "ja"}
        problems = lint(write_agent(self.root / "agents", name="case-worker", meta=meta))
        self.assertIn("case_file must be true or false.", problems)


class CaseHelpersTests(TestCase):
    def test_attempts_are_clamped(self):
        for value, expected in ((8, 8), (3, 5), (20, 10)):
            with override_settings(JEEVES_CASE_MAX_ATTEMPTS=value):
                self.assertEqual(casework.attempt_limit(8), expected)

    def test_parse_refuses_bad_reads(self):
        base = json.loads(decision())
        self.assertIsNone(casework.parse({**base, "query": " "}))
        self.assertIsNone(
            casework.parse({**base, "action": "read_source", "source_urn": "kein urn"})
        )

    def test_finish_without_outcome_follows_status(self):
        base = json.loads(decision("finish"))
        self.assertEqual(casework.parse({**base, "status": "ok"})["outcome"], "solved")
        self.assertEqual(casework.parse({**base, "status": "unclear"})["outcome"], "gave_up")

    def test_hypothesis_history_records_changes_only(self):
        first = casework.merge_hypotheses([], [PHISHING], step=0)
        same = casework.merge_hypotheses(first, [PHISHING], step=1)
        self.assertEqual(len(same[0]["history"]), 1)
        confirmed = casework.merge_hypotheses(
            same, [{**PHISHING, "status": "confirmed", "confidence": "high"}], step=2
        )
        self.assertEqual(
            [(e["step"], e["status"]) for e in confirmed[0]["history"]],
            [(0, "open"), (2, "confirmed")],
        )

    def test_hypotheses_are_capped_and_checked(self):
        many = [{**PHISHING, "key": f"H{i}"} for i in range(10)]
        self.assertEqual(len(casework.merge_hypotheses([], many, step=0)), 6)
        bad = [{**PHISHING, "status": "vielleicht"}]
        self.assertEqual(casework.merge_hypotheses([], bad, step=0), [])

    def test_failed_step_never_counts_as_useful(self):
        steps = casework.assess_last_step(
            [{"index": 0, "status": "error"}], {"finding": "x", "last_step_useful": "yes"}
        )
        self.assertFalse(steps[0]["useful"])

    def test_stall_after_two_steps_without_finding(self):
        self.assertFalse(casework.stalled([{"useful": False}]))
        self.assertTrue(casework.stalled([{"useful": True}, {"useful": False}, {"useful": False}]))
        self.assertFalse(casework.stalled([{"useful": False}, {"useful": True}]))


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()], JEEVES_CASE_MAX_ATTEMPTS=5
)
class CaseRunnerTests(TempDefinitions):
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
        conn = Connection.objects.create(
            name="Agira", slug="agira", kind="mcp", config={"url": "https://x"}
        )
        schema = {"type": "object", "properties": {"project": {}, "title": {}, "type": {}}}
        sync_tools(conn, [ToolSpec("create_item", "", schema)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "write", by_user=self.user, target_args=["project"])
        write_agent(self.root / "agents", name="case-worker", meta=CASE_META)
        self.search = mock.patch("jeeves.agents.casework.context.search", return_value=[])
        self.search.start()
        self.addCleanup(self.search.stop)

    def drive(self, texts, max_jobs=30):
        run = runner.start(
            "case-worker",
            {"project_id": "agira-7"},
            on_behalf_of=self.user,
            task_urn="jeeves:task:1",
        )
        with override_provider("fake", SequenceProvider(texts)) as fake:
            for _ in range(max_jobs):
                if run.phase == AgentRun.Phase.DONE:
                    break
                run = runner.decide(run) if run.phase == "decide" else runner.run_step(run)
        return run, fake

    def test_search_step_reads_the_context_and_comes_back(self):
        run, fake = self.drive([search(), done(useful="yes")])
        self.assertEqual((run.status, run.outcome), ("ok", "solved"))
        self.assertEqual(run.steps[0]["kind"], "search")
        self.assertEqual(run.steps[0]["status"], "empty")
        self.assertTrue(run.steps[0]["useful"])
        self.assertEqual(run.hypotheses[0]["key"], "H1")
        self.assertIn("attempts_left", fake.requests[0].messages[0].content)
        self.assertIn("hypotheses", fake.requests[1].messages[0].content)

    def test_solved_case_without_proposal_still_goes_to_the_person(self):
        run, _ = self.drive([search(), done()])
        proposal = Proposal.objects.get(skill="agent:case-worker")
        self.assertEqual((proposal.status, proposal.category), (Proposal.Status.UNCLEAR, "C"))
        self.assertEqual(run.proposal_urn, str(proposal.urn))

    def test_solved_case_with_a_step_proposal_has_no_own_proposal(self):
        skill = decision(
            "run_skill", skill="triage", inputs_json=json.dumps({"text": "x"}), query=""
        )
        run, _ = self.drive([skill, envelope(), done()])
        self.assertEqual(run.outcome, "solved")
        self.assertFalse(Proposal.objects.filter(skill="agent:case-worker").exists())
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_skill_step_target_comes_from_the_task(self):
        skill = decision(
            "run_skill",
            skill="triage",
            inputs_json=json.dumps({"text": "x", "project_id": "agira-666"}),
        )
        self.drive([skill, envelope(), done()])
        self.assertEqual(Proposal.objects.get().actions[0]["arguments"]["project"], "agira-7")

    def test_read_step_uses_the_context(self):
        with (
            mock.patch("jeeves.agents.casework.context.text_for", return_value="Hallo") as text,
            mock.patch("jeeves.agents.casework.context.title_for", return_value="Mail"),
        ):
            run, _ = self.drive(
                [decision("read_source", source_urn="jeeves:mail:7"), done(useful="yes")]
            )
        text.assert_called_once()
        self.assertEqual(run.steps[0]["kind"], "read")
        self.assertEqual(run.steps[0]["result"]["text"], "Hallo")
        self.assertFalse(SkillRun.objects.exists())

    def test_repeated_step_is_not_run(self):
        run, _ = self.drive([search(), search(useful="yes", finding="nichts"), done()])
        self.assertEqual(run.steps[1]["status"], "skipped")
        self.assertFalse(run.steps[1]["useful"])
        self.assertEqual(casework.context.search.call_count, 1)

    def test_two_steps_without_finding_give_up(self):
        run, _ = self.drive(
            [search("a"), search("b", useful="no"), search("c", useful="no"), done()]
        )
        self.assertEqual(
            (run.status, run.error_type, run.outcome), ("unclear", "stalled", "gave_up")
        )
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.UNCLEAR)

    def test_attempts_are_limited(self):
        texts = [search(f"q{i}", useful="yes" if i else "n/a") for i in range(10)]
        run, _ = self.drive(texts)
        self.assertEqual((run.error_type, run.outcome), ("attempt_limit", "gave_up"))
        self.assertEqual(len(run.steps), 5)

    def test_partial_outcome_is_unclear(self):
        run, _ = self.drive([search(), done("partial")])
        self.assertEqual((run.status, run.outcome), ("unclear", "partial"))

    def test_unreadable_decision_gives_up(self):
        run, _ = self.drive(["kein json"])
        self.assertEqual((run.error_type, run.outcome), ("decision_unreadable", "gave_up"))
