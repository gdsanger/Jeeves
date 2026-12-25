import re
from datetime import timedelta
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from django_q.exceptions import TimeoutException
from django_q.models import Schedule

from jeeves.agents.models import AgentRun
from jeeves.agents.tests import SequenceProvider, TempDefinitions, finish, step, write_agent
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import jobs, service
from jeeves.orchestration.models import Autonomy, Event, Task
from jeeves.rules.models import Rule
from jeeves.skills.models import SkillRun
from jeeves.skills.tests import envelope


class Jobs:
    """Captures queued jobs so a test can run them like the django-q cluster would."""

    def __init__(self, test):
        self.test = test
        self.queue = []

    def __enter__(self):
        self.patch = mock.patch(
            "jeeves.orchestration.service.async_task",
            side_effect=lambda func, *args, **kw: self.queue.append((func, args, kw)),
        )
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()

    def submit(self, *args, **kwargs):
        with self.test.captureOnCommitCallbacks(execute=True):
            return service.submit(*args, **kwargs)

    def drain(self, limit=30):
        ran = []
        for _ in range(limit):
            if not self.queue:
                break
            func, args, kw = self.queue.pop(0)
            self.test.assertLessEqual(kw["timeout"], settings.LLM_TASK_TIMEOUT_MAX)
            with self.test.captureOnCommitCallbacks(execute=True):
                getattr(jobs, func.rsplit(".", 1)[1])(*args)
            ran.append(func)
        return ran


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class OrchestrationTests(TempDefinitions):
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
        self.inputs = {"text": "Login geht nicht", "project_id": "agira-7"}

    def skill_task(self, q, origin="user"):
        return q.submit(
            "skill",
            "triage",
            self.inputs,
            on_behalf_of=self.user,
            origin=origin,
            origin_urn="jeeves:upload:1",
        )

    # Submitting

    def test_user_task_is_queued_and_runs_the_skill(self):
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope()])):
            task = self.skill_task(q)
            self.assertEqual(task.status, "queued")
            q.drain()
        task.refresh_from_db()
        self.assertEqual((task.status, task.result_status, task.attempts), ("done", "ok", 1))
        run = SkillRun.objects.get()
        self.assertEqual(task.run_urn, str(run.urn))
        self.assertEqual(run.task_urn, str(task.urn))
        actions = AuditEntry.objects.values_list("action", flat=True)
        self.assertIn("orchestration.task_submitted", actions)
        self.assertIn("orchestration.task_finished", actions)

    def test_a_task_runs_only_once(self):
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope()])):
            task = self.skill_task(q)
            q.queue.append(q.queue[0])
            q.drain()
        self.assertEqual(SkillRun.objects.count(), 1)
        task.refresh_from_db()
        self.assertEqual(task.attempts, 1)

    def test_skill_error_fails_the_task(self):
        ModelPrice.objects.all().delete()
        with Jobs(self) as q:
            task = self.skill_task(q)
            q.drain()
        task.refresh_from_db()
        self.assertEqual((task.status, task.error_type), ("failed", "no_price"))

    def test_timeout_leaves_a_terminal_state(self):
        def hang(name, inputs, *, on_behalf_of, task_urn, **kw):
            SkillRun.objects.create(
                skill=name, status="running", task_urn=task_urn, on_behalf_of=on_behalf_of
            )
            raise TimeoutException("timeout")

        with Jobs(self) as q, mock.patch.object(jobs, "run_skill", hang):
            task = self.skill_task(q)
            with self.assertRaises(TimeoutException):
                q.drain()
        task.refresh_from_db()
        self.assertEqual((task.status, task.error_type), ("failed", "timeout"))
        self.assertEqual(SkillRun.objects.get().error_type, "timeout")

    # Emergency stop

    def test_emergency_stop_holds_autonomous_tasks_only(self):
        service.pause(by_user=self.user)
        with Jobs(self) as q:
            held = self.skill_task(q, origin="event")
            queued = self.skill_task(q, origin="user")
        self.assertEqual((held.status, queued.status), ("held", "queued"))
        self.assertEqual(len(q.queue), 1)
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            service.resume(by_user=self.user)
        held.refresh_from_db()
        self.assertEqual(held.status, "queued")
        self.assertEqual(q.queue[0][1], (held.pk,))
        self.assertEqual(
            list(
                AuditEntry.objects.filter(action__startswith="orchestration.p").values_list(
                    "action", flat=True
                )
            ),
            ["orchestration.paused"],
        )

    def test_emergency_stop_keeps_category_a_pending(self):
        Rule.objects.create(name="alles A", effect={"category": "A"})
        service.pause(by_user=self.user)
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope()])):
            self.skill_task(q, origin="user")
            q.drain()
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_pause_after_queueing_holds_at_claim(self):
        with Jobs(self) as q:
            task = self.skill_task(q, origin="schedule")
            service.pause(by_user=self.user)
            q.drain()
        task.refresh_from_db()
        self.assertEqual(task.status, "held")
        self.assertFalse(SkillRun.objects.exists())

    # Events

    def test_event_is_accepted_once_and_starts_triggered_agents(self):
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            event, created = service.accept_event(
                source="m365",
                external_id="AAMk-1",
                type="mail.received",
                on_behalf_of=self.user,
                object_urn="m365:message:AAMk-1",
                payload={"subject_hash": "x"},
            )
            again, created_again = service.accept_event(
                source="m365", external_id="AAMk-1", type="mail.received", on_behalf_of=self.user
            )
            other, _ = service.accept_event(
                source="m365", external_id="AAMk-2", type="calendar.changed", on_behalf_of=self.user
            )
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(event.pk, again.pk)
        task = Task.objects.get()
        self.assertEqual((task.kind, task.name, task.origin), ("agent", "mail-butler", "event"))
        self.assertEqual(task.origin_urn, str(event.urn))
        self.assertEqual(task.inputs["event"]["object_urn"], "m365:message:AAMk-1")
        self.assertEqual(Event.objects.count(), 2)
        self.assertEqual(len(q.queue), 1)

    # Agents through the orchestrator

    def test_agent_task_runs_step_by_step(self):
        texts = [step(), envelope(), finish()]
        with Jobs(self) as q, override_provider("fake", SequenceProvider(texts)):
            task = q.submit(
                "agent",
                "mail-butler",
                {"project_id": "agira-7"},
                on_behalf_of=self.user,
                origin="user",
            )
            ran = q.drain()
        task.refresh_from_db()
        self.assertEqual((task.status, task.result_status), ("done", "ok"))
        self.assertEqual(ran[0], service.JOB_RUN_TASK)
        self.assertEqual(ran.count(service.JOB_AGENT_STEP), 3)
        run = AgentRun.objects.get()
        self.assertEqual(task.run_urn, str(run.urn))
        self.assertEqual(SkillRun.objects.get().task_urn, str(task.urn))

    def test_a_bug_in_a_step_ends_the_run_instead_of_leaving_it_running(self):
        with (
            Jobs(self) as q,
            override_provider("fake", SequenceProvider([finish()])),
            mock.patch("jeeves.agents.runner.decide", side_effect=TypeError("bug")),
        ):
            task = q.submit(
                "agent",
                "mail-butler",
                {"project_id": "agira-7"},
                on_behalf_of=self.user,
                origin="user",
            )
            with self.assertRaises(TypeError):
                q.drain()
        task.refresh_from_db()
        run = AgentRun.objects.get()
        self.assertEqual((task.status, task.error_type), ("failed", "step_failed"))
        self.assertEqual((run.status, run.error_type), ("error", "step_failed"))
        proposal = Proposal.objects.get(skill="agent:mail-butler")
        self.assertIn("Programmfehler", proposal.title)

    def test_cancelled_agent_stops_before_the_next_step(self):
        with Jobs(self) as q, override_provider("fake", SequenceProvider([step(), envelope()])):
            task = q.submit(
                "agent",
                "mail-butler",
                {"project_id": "agira-7"},
                on_behalf_of=self.user,
                origin="user",
            )
            q.drain(limit=2)  # start + first decision
            service.cancel(task, by_user=self.user)
            q.drain()
        run = AgentRun.objects.get()
        self.assertEqual((run.status, run.error_type), ("error", "cancelled"))
        self.assertFalse(SkillRun.objects.exists())

    def test_paused_agent_is_held_and_resumes(self):
        texts = [step(), envelope(), finish()]
        with Jobs(self) as q, override_provider("fake", SequenceProvider(texts)):
            task = q.submit(
                "agent",
                "mail-butler",
                {"project_id": "agira-7"},
                on_behalf_of=self.user,
                origin="schedule",
                origin_urn="jeeves:schedule:mail-butler",
            )
            q.drain(limit=2)
            service.pause(by_user=self.user)
            q.drain()
            task.refresh_from_db()
            self.assertEqual(task.status, "held")
            with self.captureOnCommitCallbacks(execute=True):
                service.resume(by_user=self.user)
            q.drain()
        task.refresh_from_db()
        self.assertEqual((task.status, task.result_status), ("done", "ok"))

    # Recovery after a restart

    def stale(self, *objects):
        long_ago = timezone.now() - timedelta(hours=2)
        for obj in objects:
            type(obj).objects.filter(pk=obj.pk).update(updated_at=long_ago)

    def running_skill_task(self, attempts=1):
        task = Task.objects.create(
            kind="skill",
            name="triage",
            inputs=self.inputs,
            origin="event",
            status="running",
            attempts=attempts,
            on_behalf_of=self.user,
        )
        SkillRun.objects.create(
            skill="triage", status="running", task_urn=str(task.urn), on_behalf_of=self.user
        )
        self.stale(task)
        return task

    def test_interrupted_task_without_write_is_started_again(self):
        task = self.running_skill_task()
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(service.recover(), 1)
        task.refresh_from_db()
        self.assertEqual(task.status, "queued")
        self.assertEqual(SkillRun.objects.get().error_type, "interrupted")
        self.assertEqual(len(q.queue), 1)

    def test_interrupted_task_gives_up_after_max_attempts(self):
        task = self.running_skill_task(attempts=settings.JEEVES_TASK_MAX_ATTEMPTS)
        with Jobs(self), self.captureOnCommitCallbacks(execute=True):
            service.recover()
        task.refresh_from_db()
        self.assertEqual((task.status, task.error_type), ("failed", "interrupted"))

    def test_interrupted_task_that_wrote_is_never_restarted(self):
        task = self.running_skill_task()
        proposal = Proposal.objects.create(
            skill="triage",
            run_urn="jeeves:run:1",
            category="A",
            status="executed",
            title="t",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        SkillRun.objects.update(proposal_urn=str(proposal.urn))
        ActionExecution.objects.create(proposal=proposal, index=0, name="a", status="ok")
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            service.recover()
        task.refresh_from_db()
        self.assertEqual((task.status, task.error_type), ("failed", "interrupted_after_write"))
        self.assertEqual(q.queue, [])

    def test_fresh_running_task_is_left_alone(self):
        task = self.running_skill_task()
        Task.objects.filter(pk=task.pk).update(updated_at=timezone.now())
        with Jobs(self) as q:
            self.assertEqual(service.recover(), 0)
        self.assertEqual(q.queue, [])

    def test_interrupted_agent_that_wrote_is_never_restarted(self):
        task = Task.objects.create(
            kind="agent",
            name="mail-butler",
            origin="event",
            status="running",
            attempts=1,
            on_behalf_of=self.user,
        )
        run = AgentRun.objects.create(
            agent="mail-butler",
            status="running",
            phase="decide",
            has_written=True,
            task_urn=str(task.urn),
            on_behalf_of=self.user,
        )
        task.run_urn = str(run.urn)
        task.save()
        self.stale(task, run)
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            service.recover()
        task.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(task.error_type, "interrupted_after_write")
        self.assertEqual(run.status, "error")
        self.assertEqual(q.queue, [])

    def test_interrupted_agent_without_write_continues(self):
        task = Task.objects.create(
            kind="agent",
            name="mail-butler",
            origin="event",
            status="running",
            attempts=1,
            on_behalf_of=self.user,
        )
        run = AgentRun.objects.create(
            agent="mail-butler",
            status="running",
            phase="decide",
            task_urn=str(task.urn),
            on_behalf_of=self.user,
        )
        task.run_urn = str(run.urn)
        task.save()
        self.stale(task, run)
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            service.recover()
        self.assertEqual(q.queue[0][:2], (service.JOB_AGENT_STEP, (run.pk,)))

    # Schedules

    def test_schedule_fires_an_agent_task(self):
        get_user_model().objects.filter(pk=self.user.pk).update(
            username=settings.JEEVES_PRINCIPAL_USERNAME
        )
        with Jobs(self), self.captureOnCommitCallbacks(execute=True):
            jobs.fire_schedule("mail-butler")
        task = Task.objects.get()
        self.assertEqual(
            (task.origin, task.origin_urn), ("schedule", "jeeves:schedule:mail-butler")
        )

    def test_sync_schedules(self):
        Schedule.objects.create(name="jeeves:agent:old", func="x", schedule_type=Schedule.HOURLY)
        Schedule.objects.create(name="fremd", func="x", schedule_type=Schedule.HOURLY)
        call_command("sync_schedules", stdout=open("/dev/null", "w"))
        names = set(Schedule.objects.values_list("name", flat=True))
        self.assertEqual(
            names,
            {
                "jeeves:recover",
                "jeeves:notices",
                "jeeves:calendar",
                "jeeves:health",
                "jeeves:push",
                "jeeves:agira-merges",
                "jeeves:support-agira",
                "jeeves:mail",
                "jeeves:reindex",
                "jeeves:matter-topics",
                "jeeves:sync-sources",
                "jeeves:sync-github",
                "jeeves:sync-improvements",
                "jeeves:experience",
                "jeeves:expire-proposals",
                "jeeves:chat-retention",
                "jeeves:energy",
                "jeeves:weekly-review",
                "jeeves:social",
                "jeeves:sent-mail",
                "jeeves:follow-ups",
                "jeeves:backup",
                "jeeves:briefing",
                "jeeves:agent:mail-butler",
                "fremd",
            },
        )
        agent = Schedule.objects.get(name="jeeves:agent:mail-butler")
        self.assertEqual((agent.cron, agent.args), ("0 7 * * 1-5", "'mail-butler'"))
        call_command("sync_schedules", stdout=open("/dev/null", "w"))
        self.assertEqual(Schedule.objects.count(), 25)

    def test_autonomy_is_a_singleton(self):
        self.assertEqual(Autonomy.current().pk, Autonomy.current().pk)
        self.assertFalse(service.is_paused())


class EveryRunHasATaskContract(SimpleTestCase):
    """Runs start only through the orchestrator (ADR 0026, CLAUDE.md).

    Outside ``jeeves.orchestration`` (and the agent runner, which the orchestrator drives), no
    module calls ``run_skill`` or the agent runner.
    """

    PATTERN = re.compile(r"\brun_skill\(|agents\.runner|from jeeves\.agents import runner")
    ALLOWED = {"orchestration", "agents", "skills"}

    def test_only_the_orchestrator_starts_runs(self):
        root = Path(settings.BASE_DIR) / "jeeves"
        offenders = []
        for path in root.rglob("*.py"):
            parts = path.relative_to(root).parts
            if parts[0] in self.ALLOWED or path.name.startswith("test"):
                continue
            if self.PATTERN.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(root)))
        self.assertEqual(offenders, [])
