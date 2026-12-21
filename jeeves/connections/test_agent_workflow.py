"""Guarantees of the agent workflow that opens the draft PR (ADR 0135, ADR 0139).

The workflow runs on GitHub, so these tests read its file: models run only in jobs without
write permissions, the Claude step gets no GitHub token and no shell, and only the model-free
jobs write (a draft PR from ``jeeves/issue-<n>``, comments). Nothing merges.
"""

import importlib.util
import re

import yaml
from django.conf import settings
from django.test import SimpleTestCase

WORKFLOW = settings.BASE_DIR / ".github" / "workflows" / "jeeves-agent.yml"
PUBLISH = settings.BASE_DIR / ".github" / "jeeves-agent" / "publish.py"
MODEL_STEP = re.compile(r"codex-action|claude ")


def load_publish():
    spec = importlib.util.spec_from_file_location("jeeves_agent_publish", PUBLISH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AgentWorkflowContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.jobs = cls.workflow["jobs"]

    def steps_text(self, job):
        return [yaml.safe_dump(step) for step in self.jobs[job]["steps"]]

    def test_default_permissions_are_read_only(self):
        self.assertEqual(
            self.workflow["permissions"],
            {"contents": "read", "issues": "read", "pull-requests": "read"},
        )

    def test_models_run_only_in_jobs_without_write_permissions(self):
        for name, job in self.jobs.items():
            writes = any(v == "write" for v in (job.get("permissions") or {}).values())
            runs_model = any(MODEL_STEP.search(text) for text in self.steps_text(name))
            with self.subTest(job=name):
                self.assertFalse(writes and runs_model)
        self.assertTrue(any(MODEL_STEP.search(t) for t in self.steps_text("agent")))
        self.assertTrue(any(MODEL_STEP.search(t) for t in self.steps_text("auto-review")))

    def test_claude_gets_no_token_and_no_shell(self):
        step = next(s for s in self.jobs["agent"]["steps"] if "claude " in str(s.get("run", "")))
        self.assertEqual(set(step["env"]), {"ANTHROPIC_API_KEY"})
        self.assertIn("--tools 'Read,Glob,Grep,Edit,Write'", step["run"])
        self.assertNotIn("Bash", step["run"])
        checkout = self.jobs["agent"]["steps"][0]
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_writing_jobs_never_merge(self):
        text = WORKFLOW.read_text(encoding="utf-8") + PUBLISH.read_text(encoding="utf-8")
        for forbidden in ("/merge", "pr merge", "auto_merge", "--force", "push -f"):
            self.assertNotIn(forbidden, text)
        self.assertIn('"draft=true"', PUBLISH.read_text(encoding="utf-8"))
        self.assertEqual(
            self.jobs["publish"]["if"],
            "inputs.role == 'implement' && needs.agent.outputs.changed == 'true'",
        )

    def test_the_patch_may_not_touch_workflows_or_git(self):
        publish = load_publish()
        self.assertEqual(
            publish.forbidden(["jeeves/a.py", ".github/workflows/x.yml", ".git/config", ".github"]),
            [".github/workflows/x.yml", ".git/config", ".github"],
        )
        self.assertEqual(publish.forbidden(["docs/.github-notes.md", "a/.github/b"]), [])

    def test_the_patch_is_tidied_with_the_locked_ruff(self):
        """The agent cannot run ruff; the model-free job does, with uv.lock's version."""
        publish = load_publish()
        version = publish.ruff_version(settings.BASE_DIR / "uv.lock")
        self.assertRegex(version, r"^[0-9]+\.[0-9]+")
        source = PUBLISH.read_text(encoding="utf-8")
        self.assertLess(source.index("ruff_version()"), source.index('"git", "apply"'))
        self.assertLess(source.index("tidy(changed"), source.index('"commit"'))

    def test_an_implementation_without_change_is_explained_not_failed(self):
        """An issue that needs no code ends with a comment on the issue, not a red run."""
        package = next(
            s for s in self.jobs["agent"]["steps"] if s.get("name") == "Package the implementation"
        )
        self.assertNotIn("test -s", package["run"])
        self.assertIn("changed=false", package["run"])
        self.assertEqual(
            self.jobs["agent"]["outputs"]["changed"], "${{ steps.package.outputs.changed }}"
        )
        job = self.jobs["no-change"]
        self.assertEqual(
            job["if"], "inputs.role == 'implement' && needs.agent.outputs.changed == 'false'"
        )
        self.assertEqual(job["permissions"], {"issues": "write"})
        self.assertFalse(any(MODEL_STEP.search(t) for t in self.steps_text("no-change")))
