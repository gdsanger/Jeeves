"""Read-only code research with the Claude Agent SDK (ADR 0057)."""

import asyncio
import os
import tempfile
import threading
from decimal import Decimal
from pathlib import Path
from unittest import mock

import anyio
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.agents import code_research as cr
from jeeves.ai.models import AiCall, ModelPrice
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection

GOOD = {
    "status": "ok",
    "answer": "Der Export filtert nach Mandant.",
    "cause": "Der Filter fehlt beim Sammelexport.",
    "hypotheses": [
        {
            "hypothesis": "Filter fehlt",
            "evidence": "core/export.py:10-20 filtert nicht",
            "likelihood": "hoch",
        },
        {"hypothesis": "", "evidence": "leer", "likelihood": "niedrig"},
    ],
    "locations": [
        {"path": "core/export.py", "lines": "10-20", "note": "Filter"},
        {"path": "core/erfunden.py", "lines": "1", "note": "gibt es nicht"},
        {"path": "../../etc/passwd", "lines": "1", "note": "außerhalb"},
    ],
    "fix_idea": "Filter ergänzen (Vorschlag).",
    "fix_steps": ["In core/export.py den Mandantenfilter ergänzen", "Test ergänzen"],
    "workaround": "",
    "verification": "Export mit Mandant 2 prüfen.",
    "confidence": "mittel",
    "open_questions": ["Tritt es nur bei Mandant 2 auf?"],
}


class GuardTests(SimpleTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        (self.root / "core").mkdir(parents=True)
        (self.root / "core" / "export.py").write_text("x = 1\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_only_read_tools(self):
        for tool in ("Bash", "Write", "Edit", "WebFetch", "WebSearch", "Agent", "NotebookEdit"):
            self.assertFalse(cr.tool_allowed(self.root, tool, {})[0], tool)
        for tool in cr.READ_TOOLS:
            self.assertTrue(cr.tool_allowed(self.root, tool, {})[0], tool)

    def test_the_structured_answer_passes_the_guard(self):
        # Regression: the guard refused Claude Code's StructuredOutput tool, so every session
        # ended without an answer ("Ohne klares Ergebnis"), whatever the case (ADR 0085).
        self.assertTrue(cr.tool_allowed(self.root, cr.OUTPUT_TOOL, {"status": "ok"})[0])
        hook = cr._hook(self.root)
        self.assertEqual(
            asyncio.run(hook({"tool_name": "StructuredOutput", "tool_input": {}}, "t", None)), {}
        )

    def test_paths_stay_inside_the_checkout(self):
        allowed = [
            ("Read", {"file_path": "core/export.py"}),
            ("Read", {"file_path": str(self.root / "core" / "export.py")}),
            ("Grep", {"pattern": "def ", "path": "core", "glob": "*.py"}),
            ("Glob", {"pattern": "**/*.py"}),
        ]
        refused = [
            ("Read", {"file_path": "/proc/self/environ"}),
            ("Read", {"file_path": "../secret"}),
            ("Read", {"file_path": str(self.root.parent / "home" / ".claude.json")}),
            ("Grep", {"pattern": "KEY", "path": "/app"}),
            ("Grep", {"pattern": "KEY", "glob": "../**"}),
            ("Glob", {"pattern": "/etc/*"}),
            ("Glob", {"pattern": "../**"}),
            ("Glob", {"pattern": "*", "path": "/"}),
        ]
        for tool, args in allowed:
            self.assertTrue(cr.tool_allowed(self.root, tool, args)[0], (tool, args))
        for tool, args in refused:
            self.assertFalse(cr.tool_allowed(self.root, tool, args)[0], (tool, args))

    def test_a_link_out_of_the_checkout_is_removed(self):
        (self.root / "leak").symlink_to("/etc")
        (self.root / ".git").mkdir()
        cr._strip(self.root)
        self.assertFalse((self.root / "leak").exists())
        self.assertFalse((self.root / ".git").exists())
        self.assertTrue((self.root / "core" / "export.py").exists())

    def test_hook_denies_with_a_reason(self):
        hook = cr._hook(self.root)
        denied = asyncio.run(
            hook({"tool_name": "Bash", "tool_input": {"command": "env"}}, "t1", None)
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        allowed = asyncio.run(
            hook({"tool_name": "Read", "tool_input": {"file_path": "core/export.py"}}, "t2", None)
        )
        self.assertEqual(allowed, {})

    def test_repo_and_ref_names(self):
        for good in ("gdsanger/Agira", "gdsanger/my.repo-1"):
            self.assertTrue(cr.valid_repo(good))
        for bad in ("gdsanger", "../x/y", "a/b/c", "https://github.com/a/b", "a/..", None, 5):
            self.assertFalse(cr.valid_repo(bad), bad)
        self.assertTrue(cr.valid_ref("main"))
        self.assertFalse(cr.valid_ref("--upload-pack=x"))

    def test_options_are_read_only_and_isolated(self):
        with override_settings(ANTHROPIC_API_KEY="sk-test"):
            options = cr._options(self.root, self.root.parent / "home", Decimal("2"))
        self.assertEqual(options.tools, list(cr.READ_TOOLS))
        self.assertEqual(options.permission_mode, "dontAsk")
        self.assertEqual(options.setting_sources, [])
        self.assertEqual(options.cwd, str(self.root))
        self.assertEqual(options.max_budget_usd, 2.0)
        self.assertEqual(options.env["HOME"], str(self.root.parent / "home"))
        self.assertIn("PreToolUse", options.hooks)


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    ANTHROPIC_API_KEY="sk-test",
    JEEVES_CODE_RESEARCH_MODEL="claude-opus-5-5",
    JEEVES_CODE_RESEARCH_COST_LIMIT_EUR="2",
    JEEVES_AI_MONTHLY_BUDGET_EUR="50",
)
class ResearchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        connection = Connection.objects.create(
            name="GitHub", slug="github", kind=Connection.Kind.GITHUB
        )
        connection.set_secret("ghp_readonly")
        connection.save()
        self.cloned = []

    def cloner(self, repo, target, *, token, ref=""):
        self.cloned.append((repo, token, ref))
        (target / "core").mkdir(parents=True)
        (target / "core" / "export.py").write_text("x = 1\n")
        return target

    def run_research(self, session, **kwargs):
        return cr.research(
            repo="gdsanger/Agira",
            question="Wo wird exportiert?",
            case_text="Export leer",
            run_urn="jeeves:task:7",
            on_behalf_of=self.user,
            session=session,
            cloner=self.cloner,
            **kwargs,
        )

    def test_ok_session_is_booked_from_our_price_table(self):
        seen = {}

        async def session(prompt, options):
            seen["prompt"], seen["options"] = prompt, options
            self.assertTrue(Path(options.cwd, "core", "export.py").exists())
            return cr.SessionResult(
                structured_output=GOOD,
                model_usage={
                    "claude-opus-5-5": {
                        "inputTokens": 100_000,
                        "outputTokens": 10_000,
                        "cacheReadInputTokens": 0,
                        "cacheCreationInputTokens": 0,
                        "costUSD": 99.0,
                    }
                },
                num_turns=7,
            )

        outcome = self.run_research(session)
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(self.cloned, [("gdsanger/Agira", "ghp_readonly", "")])
        self.assertIn("<question>\nWo wird exportiert?", seen["prompt"])
        self.assertIn("<case>\nExport leer", seen["prompt"])
        call = AiCall.objects.get()
        # 0.1 MTok x 4 USD + 0.01 MTok x 20 USD = 0.6 USD; never the SDK's own 99 USD.
        self.assertEqual(call.kind, AiCall.Kind.AGENT)
        self.assertEqual(call.run_urn, "jeeves:task:7")
        self.assertEqual(call.cost_eur, Decimal("0.6") * Decimal("0.86"))
        self.assertEqual(outcome.cost_eur, call.cost_eur)
        self.assertEqual([loc["path"] for loc in outcome.result["locations"]], ["core/export.py"])
        self.assertEqual(outcome.result["dropped_locations"], 2)
        # Hypotheses without text are dropped; steps, check and turns are kept.
        self.assertEqual([h["hypothesis"] for h in outcome.result["hypotheses"]], ["Filter fehlt"])
        self.assertEqual(len(outcome.result["fix_steps"]), 2)
        self.assertEqual(outcome.result["turns"], 7)
        self.assertIn("<repository>gdsanger/Agira</repository>", seen["prompt"])
        self.assertFalse(Path(seen["options"].cwd).exists(), "checkout is deleted")
        entry = AuditEntry.objects.get(action="agents.code_research")
        self.assertEqual(entry.details["repo"], "gdsanger/Agira")
        self.assertNotIn("answer", entry.details)

    def test_session_cap_is_the_smaller_of_limit_and_budget_left(self):
        AiCall.objects.create(
            provider="anthropic",
            model="x",
            requested_model="x",
            kind=AiCall.Kind.COMPLETE,
            status=AiCall.Status.OK,
            cost_eur=Decimal("49.5"),
        )
        seen = {}

        async def session(prompt, options):
            seen["cap"] = options.max_budget_usd
            return cr.SessionResult(structured_output=GOOD, usage={"input_tokens": 10})

        self.run_research(session)
        self.assertAlmostEqual(seen["cap"], 0.5 / 0.86, places=4)

    def test_no_price_means_no_session(self):
        ModelPrice.objects.filter(model="claude-opus-5-5").delete()

        async def session(prompt, options):
            raise AssertionError("must not run")

        outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("error", "no_price"))
        self.assertEqual(self.cloned, [])

    def test_missing_github_connection(self):
        Connection.objects.all().delete()
        outcome = self.run_research(None)
        self.assertEqual(outcome.error_type, "github_not_configured")
        self.assertFalse(AiCall.objects.exists())

    def test_a_timeout_is_booked_at_the_cap(self):
        async def session(prompt, options):
            await asyncio.sleep(5)

        with override_settings(JEEVES_CODE_RESEARCH_TIMEOUT=0.01):
            outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("error", "timeout"))
        call = AiCall.objects.get()
        self.assertEqual((call.status, call.cost_eur), (AiCall.Status.ERROR, Decimal("2")))

    def test_a_session_that_ignores_cancellation_still_ends_the_job(self):
        # A session that swallows its cancellation (as a CLI stuck in cleanup did on the
        # ISARtec instance) must not hold the job: the backstop gives up and books a timeout.
        release = threading.Event()

        async def session(prompt, options):
            while not release.is_set():
                try:
                    await anyio.sleep(0.01)
                except BaseException:  # noqa: BLE001 - deliberately ignores the deadline
                    continue

        killed = []
        with (
            override_settings(
                JEEVES_CODE_RESEARCH_TIMEOUT=0.01, JEEVES_CODE_RESEARCH_KILL_GRACE=0.2
            ),
            mock.patch.object(cr, "_kill_sdk_children", lambda: killed.append(True)),
        ):
            outcome = self.run_research(session)
        release.set()
        self.assertEqual((outcome.status, outcome.error_type), ("error", "timeout"))
        self.assertEqual(killed, [True])
        self.assertEqual(AiCall.objects.get().status, AiCall.Status.ERROR)

    def test_a_session_error_reaches_the_caller(self):
        async def session(prompt, options):
            raise RuntimeError("CLI gone")

        outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("error", "session_failed"))

    def test_unreadable_output_is_unclear(self):
        async def session(prompt, options):
            return cr.SessionResult(structured_output={"answer": 1}, usage={"input_tokens": 5})

        outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("unclear", "unreadable_output"))
        errors = outcome.diagnostics["schema_errors"]
        self.assertTrue(any(e.startswith("answer:") for e in errors), errors)
        self.assertTrue(any("'status' is a required property" in e for e in errors), errors)

    def test_missing_output_explains_itself(self):
        async def session(prompt, options):
            return cr.SessionResult(
                usage={"input_tokens": 5},
                num_turns=12,
                subtype="success",
                text="Ich habe die Stelle gefunden: core/export.py",
                denials=[{"tool": "StructuredOutput", "target": ""}],
            )

        outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("unclear", "unreadable_output"))
        d = outcome.diagnostics
        self.assertEqual((d["subtype"], d["turns"], d["has_output"]), ("success", 12, False))
        self.assertEqual(d["schema_errors"], ["Keine strukturierte Antwort geliefert."])
        self.assertEqual(d["denials"], [{"tool": "StructuredOutput", "target": ""}])
        self.assertIn("core/export.py", d["text"])
        # The audit log gets counts, never the model's text.
        details = AuditEntry.objects.get(action="agents.code_research").details
        self.assertEqual((details["denials"], details["schema_errors"]), (1, 1))
        self.assertNotIn("core/export.py", str(details))

    def test_model_unclear_keeps_its_reason(self):
        async def session(prompt, options):
            return cr.SessionResult(
                structured_output={**GOOD, "status": "unclear"}, usage={"input_tokens": 5}
            )

        outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("unclear", "model_unclear"))
        self.assertTrue(outcome.result["answer"])

    def test_denials_from_the_sdk(self):
        denials = cr._denials(
            [
                {"tool_name": "Read", "tool_use_id": "x", "tool_input": {"file_path": "/etc/x"}},
                {"tool_name": "Bash", "tool_input": {"command": "env"}},
                "kaputt",
            ]
        )
        self.assertEqual(
            denials,
            [
                {"tool": "Read", "target": "/etc/x"},
                {"tool": "Bash", "target": ""},
                {"tool": "", "target": ""},
            ],
        )

    def test_sdk_error_result(self):
        async def session(prompt, options):
            return cr.SessionResult(is_error=True, subtype="error_max_turns", usage={})

        outcome = self.run_research(session)
        self.assertEqual((outcome.status, outcome.error_type), ("error", "error_max_turns"))

    def test_failed_clone(self):
        def cloner(repo, target, *, token, ref=""):
            raise cr.ResearchError("nope", error_type="clone_failed")

        outcome = cr.research(
            repo="gdsanger/Agira",
            question="?",
            run_urn="jeeves:task:7",
            on_behalf_of=self.user,
            session=None,
            cloner=cloner,
        )
        self.assertEqual(outcome.error_type, "clone_failed")
        self.assertEqual(AiCall.objects.get().cost_eur, 0)


class CloneTests(SimpleTestCase):
    def test_token_never_on_the_command_line(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cr.subprocess, "run") as run:
            run.return_value.stdout = b"abc123 2026-12-14 Fix\n core/x.py | 2 +-\n"
            target = Path(tmp) / "repo"
            target.mkdir()
            cr.clone("gdsanger/Agira", target, token="ghp_secret", ref="main")
            history = (target / cr.HISTORY_FILE).read_text()
        clone_call, log_call = run.call_args_list
        command, env = clone_call.args[0], clone_call.kwargs["env"]
        # A short history for "since the update" questions, readable as a plain file.
        self.assertEqual(command[command.index("--depth") + 1], "30")
        self.assertEqual(log_call.args[0][3], "log")
        self.assertIn("core/x.py", history)
        self.assertNotIn("ghp_secret", " ".join(log_call.args[0]))
        self.assertNotIn("ghp_secret", " ".join(command))
        self.assertEqual(command[-2], "https://github.com/gdsanger/Agira.git")
        self.assertIn("--depth", command)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertTrue(env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic "))
        self.assertNotIn("ghp_secret", env["GIT_CONFIG_VALUE_0"])
        self.assertNotIn("DJANGO_SECRET_KEY", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_invalid_repo_is_refused_before_git(self):
        with self.assertRaises(cr.ResearchError):
            cr.clone("../x", Path(os.devnull), token="t")


class CodeResearchOnlyReadsContract(SimpleTestCase):
    """The Agent SDK session gets Read, Grep and Glob only, no settings from the repository, and
    a guard on every call (ADR 0057)."""

    def test_session_is_read_only(self):
        self.assertEqual(cr.READ_TOOLS, ("Read", "Grep", "Glob"))
        with tempfile.TemporaryDirectory() as tmp:
            options = cr._options(Path(tmp), Path(tmp), Decimal(1))
            self.assertFalse(cr.tool_allowed(Path(tmp), "Bash", {})[0])
            self.assertFalse(cr.tool_allowed(Path(tmp), "Write", {})[0])
            # The one tool besides reading: Claude Code's structured answer, which only carries
            # the result back (ADR 0085).
            self.assertEqual(cr.OUTPUT_TOOL, "StructuredOutput")
            self.assertTrue(cr.tool_allowed(Path(tmp), cr.OUTPUT_TOOL, {})[0])
        self.assertEqual(options.tools, ["Read", "Grep", "Glob"])
        self.assertEqual(options.allowed_tools, ["Read", "Grep", "Glob"])
        self.assertEqual(options.permission_mode, "dontAsk")
        self.assertEqual(options.setting_sources, [])
        self.assertIn("PreToolUse", options.hooks)
