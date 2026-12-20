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
from jeeves.connections.mcp_client import McpError, ToolResult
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
        "tool": "",
        "arguments_json": "",
        "product": "",
        "question": "",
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
class CaseBase(TempDefinitions):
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

    def drive(self, texts, max_jobs=30, inputs=None):
        run = runner.start(
            "case-worker",
            {"project_id": "agira-7"} if inputs is None else inputs,
            on_behalf_of=self.user,
            task_urn="jeeves:task:1",
        )
        with override_provider("fake", SequenceProvider(texts)) as fake:
            for _ in range(max_jobs):
                if run.phase == AgentRun.Phase.DONE:
                    break
                run = runner.decide(run) if run.phase == "decide" else runner.run_step(run)
        return run, fake


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()], JEEVES_CASE_MAX_ATTEMPTS=5
)
class CaseRunnerTests(CaseBase):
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


def lookup(tool="agira/list_open_items", arguments=None, **fields):
    return decision(
        "call_tool", tool=tool, arguments_json=json.dumps(arguments or {"project": 7}), **fields
    )


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()], JEEVES_CASE_MAX_ATTEMPTS=5
)
class CaseToolTests(CaseBase):
    """The case worker looks things up with reading tools itself (ADR 0102)."""

    def setUp(self):
        super().setUp()
        conn = Connection.objects.get(slug="agira")
        schema = {
            "type": "object",
            "properties": {"project": {"type": "integer"}},
            "required": ["project"],
        }
        sync_tools(
            conn,
            [
                ToolSpec("create_item", "", Tool.objects.get(name="create_item").input_schema),
                ToolSpec("list_open_items", "Offene Issues eines Projekts.", schema),
            ],
            on_behalf_of=self.user,
        )
        classify_tool(Tool.objects.get(name="list_open_items"), "read", by_user=self.user)
        self.call = mock.patch(
            "jeeves.agents.casework.call_tool",
            return_value=ToolResult(is_error=False, texts=["#812 Filter in Phönix"]),
        )
        self.called = self.call.start()
        self.addCleanup(self.call.stop)

    def test_read_tool_is_called_and_its_text_kept(self):
        run, fake = self.drive([lookup(), done()])
        self.assertEqual(run.steps[0]["kind"], "tool")
        self.assertEqual(run.steps[0]["status"], "ok")
        self.assertEqual(run.steps[0]["result"]["text"], "#812 Filter in Phönix")
        args, kwargs = self.called.call_args
        self.assertEqual((args[1], args[2]), ("list_open_items", {"project": 7}))
        self.assertEqual(kwargs["on_behalf_of"], self.user)
        self.assertIn("#812", fake.requests[1].messages[0].content)

    def test_only_read_tools_are_in_the_catalogue(self):
        _, fake = self.drive([done()])
        system = fake.requests[0].system
        self.assertIn("agira/list_open_items", system)
        self.assertNotIn("agira/create_item", system)

    def test_catalogue_takes_type_lists_and_missing_types(self):
        tool = Tool.objects.get(name="list_open_items")
        tool.input_schema = {
            "type": "object",
            "properties": {
                "project": {"type": "integer"},
                "status": {"type": ["string", "null"]},
                "filter": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
                "odd": "nicht-dict",
            },
            "required": ["project", 7],
        }
        tool.save()
        _, fake = self.drive([done()])
        system = fake.requests[0].system
        self.assertIn('"status": "string|null"', system)
        self.assertIn('"filter": "any"', system)
        self.assertIn('"project": "integer (required)"', system)

    def test_write_tool_is_refused_without_a_call(self):
        run, _ = self.drive([lookup("agira/create_item"), done()])
        self.assertEqual(run.steps[0]["status"], "error")
        self.assertEqual(run.steps[0]["result"]["error_type"], "tool_not_allowed")
        self.called.assert_not_called()

    def test_arguments_are_checked_against_the_schema(self):
        run, _ = self.drive([lookup(arguments={"project": "sieben"}), done()])
        self.assertEqual(run.steps[0]["result"]["error_type"], "arguments_invalid")
        self.called.assert_not_called()

    @override_settings(JEEVES_CASE_TOOL_EXCLUDE=["agira"])
    def test_excluded_connection_is_not_offered(self):
        run, _ = self.drive([lookup(), done()])
        self.assertEqual(run.steps[0]["result"]["error_type"], "tool_not_allowed")

    def test_tool_failure_is_an_error_step(self):
        self.called.side_effect = McpError("down", error_type="connect_error")
        run, _ = self.drive([lookup(), done()])
        self.assertEqual(run.steps[0]["result"]["error_type"], "connect_error")
        self.assertFalse(run.steps[0]["useful"])

    def test_repeated_lookup_is_not_run(self):
        run, _ = self.drive([lookup(), lookup(last_step_useful="yes", finding="x"), done()])
        self.assertEqual(run.steps[1]["status"], "skipped")
        self.assertEqual(self.called.call_count, 1)

    def test_unreadable_arguments_give_up(self):
        run, _ = self.drive(
            [decision("call_tool", tool="agira/list_open_items", arguments_json="[")]
        )
        self.assertEqual(run.error_type, "decision_unreadable")

    def test_skill_error_type_reaches_the_model(self):
        skill = decision("run_skill", skill="triage", inputs_json=json.dumps({"text": "x"}))
        run, fake = self.drive([skill, envelope(), done()], inputs={})
        self.assertEqual(run.steps[0]["status"], "error")
        self.assertEqual(run.steps[0]["error_type"], "target_from_model_output")
        self.assertIn("target_from_model_output", fake.requests[2].messages[0].content)


def research(product="Phönix", question="Wo filtert die Studiengruppe?", **fields):
    return decision("research_code", product=product, question=question, **fields)


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_CASE_MAX_ATTEMPTS=5,
    JEEVES_SUPPORT_SKILL="support-case",
)
class CaseResearchTests(CaseBase):
    """The case worker starts one code research itself (ADR 0102)."""

    def setUp(self):
        super().setUp()
        from jeeves.rules.models import Rule

        Rule.objects.create(
            name="Phönix",
            skill="support-case",
            conditions=[{"field": "result.product", "op": "eq", "value": "Phönix"}],
            effect={"targets": {"github_repo": "gdsanger/phoenix"}},
        )
        self.configured = mock.patch(
            "jeeves.agents.casework.code_research.is_configured", return_value=True
        )
        self.configured.start()
        self.addCleanup(self.configured.stop)
        from jeeves.agents.code_research import Outcome

        self.research = mock.patch(
            "jeeves.agents.casework.code_research.research",
            return_value=Outcome("ok", result={"answer": "Filter in courses/filters.py"}),
        )
        self.researched = self.research.start()
        self.addCleanup(self.research.stop)

    def test_research_runs_in_the_rules_repository(self):
        run, fake = self.drive([research(), done()])
        self.assertEqual(run.steps[0]["kind"], "research")
        self.assertEqual(run.steps[0]["status"], "ok")
        kwargs = self.researched.call_args.kwargs
        self.assertEqual(kwargs["repo"], "gdsanger/phoenix")
        self.assertEqual(kwargs["question"], "Wo filtert die Studiengruppe?")
        self.assertEqual(kwargs["run_urn"], run.urn)
        self.assertIn("courses/filters.py", fake.requests[1].messages[0].content)

    def test_product_without_rule_is_an_error_without_research(self):
        run, _ = self.drive([research(product="Unbekannt"), done()])
        self.assertEqual(run.steps[0]["result"]["error_type"], "missing_research_rule")
        self.researched.assert_not_called()

    def test_only_one_research_per_case(self):
        run, _ = self.drive(
            [
                research(),
                research(question="Und das Doktorat?", last_step_useful="yes", finding="x"),
                done(),
            ]
        )
        self.assertEqual(run.steps[1]["error_type"], "research_limit")
        self.assertEqual(self.researched.call_count, 1)

    @override_settings(JEEVES_CASE_CODE_RESEARCH_MAX=0)
    def test_research_can_be_switched_off(self):
        run, _ = self.drive([research(), done()])
        self.assertEqual(run.steps[0]["error_type"], "research_limit")
        self.researched.assert_not_called()

    def test_interrupted_research_is_not_run_again(self):
        run = runner.start(
            "case-worker",
            {"project_id": "agira-7"},
            on_behalf_of=self.user,
            task_urn="jeeves:task:1",
        )
        run.steps = [{"index": 0, "kind": "research", "state": "running", "product": "Phönix"}]
        run.phase = AgentRun.Phase.SKILL
        run.save()
        self.assertTrue(runner.reset_interrupted_step(run))
        run.refresh_from_db()
        self.assertEqual(
            (run.steps[0]["state"], run.steps[0]["error_type"]), ("done", "interrupted")
        )
        self.assertEqual(run.phase, AgentRun.Phase.DECIDE)


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_CASE_MAX_ATTEMPTS=5,
    JEEVES_WEB_RESEARCH_ROUND_SKILL="triage",
)
class CaseWebTests(CaseBase):
    """The case worker searches the web only through research rounds, capped (ADR 0109)."""

    def round(self, text, **fields):
        return decision(
            "run_skill", skill="triage", inputs_json=json.dumps({"text": text}), **fields
        )

    @override_settings(JEEVES_CASE_WEB_ROUNDS=1)
    def test_web_rounds_are_capped_without_a_model_call(self):
        run, fake = self.drive(
            [
                self.round("Erstattung Jahresabo"),
                envelope(),
                self.round("Rückerstattung Bedingungen", last_step_useful="yes", finding="x"),
                done(),
            ]
        )
        self.assertEqual(run.steps[0]["status"], "ok")
        self.assertEqual(run.steps[1]["error_type"], "web_limit")
        self.assertEqual(SkillRun.objects.count(), 1)
        self.assertEqual(len(fake.requests), 4)
        self.assertFalse(casework.web_allowed(run.steps))

    @override_settings(JEEVES_CASE_WEB_ROUNDS=0)
    def test_web_can_be_switched_off(self):
        run, _ = self.drive([self.round("Erstattung"), done()])
        self.assertEqual(run.steps[0]["error_type"], "web_limit")
        self.assertFalse(SkillRun.objects.exists())

    def test_other_skills_are_not_counted_as_web_rounds(self):
        with override_settings(JEEVES_WEB_RESEARCH_ROUND_SKILL="web-research-round"):
            self.assertFalse(casework.is_web_round({"kind": "skill", "skill": "triage"}))
            self.assertFalse(casework.is_web_round({"kind": "search", "query": "x"}))
            self.assertTrue(casework.is_web_round({"kind": "skill", "skill": "web-research-round"}))


class RepositoryCaseWorkerTests(TestCase):
    def test_case_worker_has_the_web_round_but_no_web_tools(self):
        agent = load("case-worker")
        self.assertIn("web-research-round", agent.skills)
        self.assertNotIn("research-report", agent.skills)
        self.assertFalse(casework.read_tools().filter(connection__kind="web").exists())


class RepositoryDraftTextTests(TestCase):
    def test_case_worker_may_draft_texts_that_leave_nothing(self):
        from jeeves.skills.definition import load as load_skill

        self.assertIn("draft-text", load("case-worker").skills)
        skill = load_skill("draft-text")
        self.assertEqual(skill.actions, ())
        self.assertFalse(skill.suggest_for)
