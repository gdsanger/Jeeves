import json
import tempfile
from datetime import timedelta
from pathlib import Path

import yaml
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from jeeves.agents import runner
from jeeves.agents.definition import AgentInvalid, lint, load
from jeeves.agents.models import AgentRun
from jeeves.ai.models import AiCall, ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.fake import FakeProvider
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.models import Connection, Tool
from jeeves.skills.models import SkillRun
from jeeves.skills.tests import envelope, write_skill


class SequenceProvider(FakeProvider):
    """Answers with the given texts in order (the last one repeats)."""

    def __init__(self, texts):
        super().__init__(text=texts[0])
        self.texts = list(texts)

    def complete(self, request):
        self.text = self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]
        return super().complete(request)


def write_agent(root: Path, name="mail-butler", meta=None, front=None, body="Kümmere dich."):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    front = front or {"name": name, "description": "Sortiert Mails."}
    (folder / "AGENT.md").write_text(f"---\n{yaml.safe_dump(front)}---\n{body}\n")
    meta = meta or {
        "model": {"provider": "fake", "model": "fake-model", "effort": "low"},
        "skills": ["triage"],
        "triggers": {"events": ["mail.received"], "schedule": "0 7 * * 1-5"},
        "limits": {"max_steps": 3},
    }
    (folder / "agent.yaml").write_text(yaml.safe_dump(meta))
    return folder


def step(skill="triage", inputs=None, reasoning="weiter"):
    return json.dumps(
        {
            "action": "run_skill",
            "skill": skill,
            "inputs_json": json.dumps(inputs or {"text": "Login geht nicht"}),
            "status": "ok",
            "summary": "",
            "reasoning": reasoning,
        }
    )


def finish(status="ok", summary="Issue vorgeschlagen."):
    return json.dumps(
        {
            "action": "finish",
            "skill": "",
            "inputs_json": "",
            "status": status,
            "summary": summary,
            "reasoning": "fertig",
        }
    )


class TempDefinitions(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "skills").mkdir()
        (self.root / "agents").mkdir()
        self._settings = override_settings(
            JEEVES_SKILLS_DIR=str(self.root / "skills"),
            JEEVES_AGENTS_DIR=str(self.root / "agents"),
        )
        self._settings.enable()
        write_skill(self.root / "skills")

    def tearDown(self):
        self._settings.disable()
        self._tmp.cleanup()


class AgentLinterTests(TempDefinitions):
    def test_valid_agent_loads(self):
        write_agent(self.root / "agents")
        agent = load("mail-butler")
        self.assertEqual(agent.skills, ("triage",))
        self.assertEqual(agent.events, ("mail.received",))
        self.assertEqual(agent.max_steps, 3)
        self.assertEqual(len(agent.version), 16)

    def test_problems_are_reported(self):
        meta = {
            "runtime": "claude_code",
            "model": {"provider": "fake"},
            "skills": ["triage", "missing"],
            "triggers": {"schedule": "jeden Morgen", "events": "mail"},
            "limits": {"max_steps": 99, "cost_limit_eur": -1},
            "extra": 1,
        }
        problems = " ".join(lint(write_agent(self.root / "agents", meta=meta)))
        for needle in (
            "runtime",
            "model needs",
            "'missing' does not exist",
            "cron",
            "triggers.events",
            "max_steps",
            "cost_limit_eur",
            "unknown keys",
        ):
            self.assertIn(needle, problems)

    def test_invalid_skill_makes_agent_invalid(self):
        (self.root / "skills" / "kaputt").mkdir()
        meta = {"model": {"provider": "fake", "model": "m"}, "skills": ["kaputt"]}
        self.assertIn(
            "does not pass the skill linter",
            " ".join(lint(write_agent(self.root / "agents", meta=meta))),
        )

    def test_loader_refuses_unknown_and_invalid(self):
        with self.assertRaises(AgentInvalid):
            load("missing")
        with self.assertRaises(AgentInvalid):
            load("../x")

    def test_lint_command(self):
        write_agent(self.root / "agents")
        call_command("lint_agents", stdout=open("/dev/null", "w"))
        (self.root / "agents" / "broken").mkdir()
        with self.assertRaises(CommandError):
            call_command(
                "lint_agents", stdout=open("/dev/null", "w"), stderr=open("/dev/null", "w")
            )


class RepositoryAgentsContract(TestCase):
    """Every agent shipped in the repository passes the linter (ADR 0025)."""

    def test_repository_agents_are_valid(self):
        call_command("lint_agents", stdout=open("/dev/null", "w"))


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class AgentRunnerTests(TempDefinitions):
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
        write_agent(self.root / "agents")

    def start(self, inputs=None):
        return runner.start(
            "mail-butler",
            inputs if inputs is not None else {"project_id": "agira-7"},
            on_behalf_of=self.user,
            task_urn="jeeves:task:1",
        )

    def drive(self, texts, inputs=None, max_jobs=20):
        run = self.start(inputs)
        with override_provider("fake", SequenceProvider(texts)) as fake:
            for _ in range(max_jobs):
                if run.phase == AgentRun.Phase.DONE:
                    break
                run = runner.decide(run) if run.phase == "decide" else runner.run_step(run)
        return run, fake

    def test_agent_runs_a_skill_then_finishes(self):
        run, fake = self.drive([step(), envelope(), finish()])
        self.assertEqual((run.status, run.phase), ("ok", "done"))
        self.assertEqual(run.summary, "Issue vorgeschlagen.")
        self.assertEqual(len(run.steps), 1)
        self.assertEqual(run.steps[0]["state"], "done")
        self.assertEqual(run.steps[0]["proposal"], Proposal.Status.PENDING)
        skill_run = SkillRun.objects.get()
        self.assertEqual(skill_run.task_urn, "jeeves:task:1")
        self.assertEqual(skill_run.source_urn, str(run.step_urn(0)))
        self.assertIn("<task_state>", fake.requests[0].messages[0].content)
        self.assertIn("triage", fake.requests[0].system)
        self.assertGreater(run.cost_eur, 0)
        self.assertFalse(run.has_written)

    def test_agent_cannot_choose_the_target(self):
        self.drive([step(inputs={"text": "x", "project_id": "agira-666"}), envelope(), finish()])
        args = Proposal.objects.get().actions[0]["arguments"]
        self.assertEqual(args["project"], "agira-7")

    def test_skill_not_allowed_is_an_error_step(self):
        run = self.start()
        with override_provider("fake", SequenceProvider([step(skill="other")])):
            run = runner.decide(run)
        self.assertEqual(run.phase, "decide")
        self.assertEqual(run.steps[0]["status"], "error")
        self.assertFalse(SkillRun.objects.exists())

    def test_disabled_skill_is_not_allowed(self):
        run = self.start()
        with override_settings(JEEVES_SKILLS_DISABLED=["triage"]):
            with override_provider("fake", SequenceProvider([step()])):
                run = runner.decide(run)
        self.assertEqual(run.steps[0]["reasoning"], "skill_not_allowed")
        self.assertFalse(SkillRun.objects.exists())

    def test_step_limit_ends_unclear_with_a_proposal(self):
        run, _ = self.drive([step(skill="other")])
        self.assertEqual((run.status, run.error_type), ("error", "step_limit"))
        self.assertEqual(len(run.steps), 3)
        proposal = Proposal.objects.get()
        self.assertEqual((proposal.status, proposal.category), (Proposal.Status.UNCLEAR, "C"))

    def test_unclear_step_is_folded_into_the_unclear_agent_proposal(self):
        long = "Die Mail ist eine automatische Ankündigung ohne Anfrage an Christian. " * 5
        run, _ = self.drive([step(), envelope(status="unclear"), finish("unclear", long)])
        step_proposal = Proposal.objects.get(skill="triage")
        agent_proposal = Proposal.objects.get(skill="agent:mail-butler")
        self.assertEqual(step_proposal.status, Proposal.Status.FOLDED)
        self.assertIn(str(agent_proposal.urn), step_proposal.decision_note)
        self.assertEqual(agent_proposal.status, Proposal.Status.UNCLEAR)
        self.assertEqual(list(run.step_proposals()), [step_proposal])
        self.assertEqual(
            agent_proposal.title,
            "mail-butler: Die Mail ist eine automatische Ankündigung ohne Anfrage an Christian.",
        )

    def test_step_missing_a_rule_target_is_not_folded(self):
        """A missing rule is the person's setup step, not an unclear case (ADR 0139)."""
        run = self.start()
        skill_run = SkillRun.objects.create(
            task_urn="jeeves:task:1",
            skill="triage",
            status="error",
            error_type="missing_rule_target",
            inputs={"text": "x"},
            source_urn=str(run.step_urn(0)),
            on_behalf_of=self.user,
        )
        missing = Proposal.objects.create(
            skill="triage",
            run_urn=str(skill_run.urn),
            category="C",
            title="Issue ohne Projekt",
            actions=[],
            status=Proposal.Status.UNCLEAR,
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )
        runner.fail(run, "step_limit")
        missing.refresh_from_db()
        self.assertEqual(missing.status, Proposal.Status.UNCLEAR)
        self.assertTrue(Proposal.objects.filter(skill="agent:mail-butler").exists())

    def test_pending_step_is_not_folded(self):
        run, _ = self.drive([step(), envelope(), finish("unclear", "Nicht sicher.")])
        self.assertEqual(Proposal.objects.get(skill="triage").status, Proposal.Status.PENDING)

    def test_unreadable_decision_is_unclear(self):
        run, _ = self.drive(["kein json"])
        self.assertEqual((run.status, run.error_type), ("unclear", "decision_unreadable"))
        self.assertTrue(Proposal.objects.filter(status=Proposal.Status.UNCLEAR).exists())

    def test_invalid_inputs_never_reach_the_model(self):
        meta = yaml.safe_load((self.root / "agents/mail-butler/agent.yaml").read_text())
        meta["input_schema"] = {"type": "object", "required": ["project_id"]}
        (self.root / "agents/mail-butler/agent.yaml").write_text(yaml.safe_dump(meta))
        run = self.start(inputs={})
        self.assertEqual((run.status, run.error_type), ("error", "input_invalid"))
        self.assertFalse(AiCall.objects.exists())

    def test_cost_limit_stops_before_the_next_call(self):
        meta = yaml.safe_load((self.root / "agents/mail-butler/agent.yaml").read_text())
        meta["limits"] = {"cost_limit_eur": 0.000001}
        (self.root / "agents/mail-butler/agent.yaml").write_text(yaml.safe_dump(meta))
        run, fake = self.drive([step(), envelope(), finish()])
        self.assertEqual(run.error_type, "cost_limit")

    def test_changed_definition_stops_the_run(self):
        run = self.start()
        (self.root / "agents/mail-butler/AGENT.md").write_text(
            "---\nname: mail-butler\ndescription: neu\n---\nAnders.\n"
        )
        with override_provider("fake", SequenceProvider([finish()])):
            run = runner.decide(run)
        self.assertEqual(run.error_type, "agent_changed")
        proposal = Proposal.objects.get(pk=int(run.proposal_urn.rsplit(":", 1)[1]))
        self.assertIn("während der Bearbeitung aktualisiert", proposal.title)
        self.assertIn("erneut anstoßen", proposal.summary)
        self.assertNotIn("agent_changed", proposal.title)

    def test_unknown_error_codes_stay_visible(self):
        self.assertEqual(runner.error_text("something_new"), "something_new")
        self.assertIn("unterbrochen", runner.error_text("interrupted"))

    def test_interrupted_step_without_write_becomes_pending(self):
        run = self.start()
        with override_provider("fake", SequenceProvider([step()])):
            run = runner.decide(run)
        run.steps = [{**run.steps[0], "state": "running"}]
        run.save()
        self.assertTrue(runner.reset_interrupted_step(run))
        self.assertEqual(run.steps[0]["state"], "pending")

    def test_interrupted_step_with_finished_skill_run_is_adopted(self):
        run = self.start()
        with override_provider("fake", SequenceProvider([step(), envelope()])):
            run = runner.decide(run)
            run = runner.run_step(run)
        run.steps = [{**run.steps[0], "state": "running"}]
        run.phase = "skill"
        run.save()
        self.assertTrue(runner.reset_interrupted_step(run))
        self.assertEqual((run.steps[0]["state"], run.phase), ("done", "decide"))
        self.assertEqual(SkillRun.objects.count(), 1)

    def test_interrupted_step_that_wrote_is_not_reset(self):
        run = self.start()
        with override_provider("fake", SequenceProvider([step(), envelope()])):
            run = runner.decide(run)
            run = runner.run_step(run)
        proposal = Proposal.objects.get()
        ActionExecution.objects.create(proposal=proposal, index=0, name="create_issue", status="ok")
        run.steps = [{**run.steps[0], "state": "running"}]
        run.save()
        self.assertFalse(runner.reset_interrupted_step(run))
        self.assertTrue(run.has_written)
