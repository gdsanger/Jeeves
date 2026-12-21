"""Guards for the Docker deployment on the Linux box (ADR 0031)."""

import os
import subprocess
from pathlib import Path

import yaml
from django.conf import settings
from django.test import SimpleTestCase

DEPLOY_DIR = Path(settings.BASE_DIR) / "deploy"


class ForcedSshCommandTests(SimpleTestCase):
    """deploy-ssh.sh accepts a git ref and nothing else (it runs as a forced SSH command)."""

    def run_script(self, original_command):
        env = {**os.environ, "SSH_ORIGINAL_COMMAND": original_command}
        # Points at a script that must never run: a valid ref would reach sudo, which the
        # tests do not exercise. Invalid refs are rejected before that.
        env["JEEVES_DEPLOY_SCRIPT"] = "/nonexistent"
        return subprocess.run(
            ["bash", str(DEPLOY_DIR / "deploy-ssh.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_rejects_anything_but_a_ref(self):
        for value in (
            "main; rm -rf /",
            "--upload-pack=touch /tmp/x",
            "$(id)",
            "main && id",
            "../../etc/passwd",
            "a" * 101,
            "main\nid",
        ):
            with self.subTest(value=value):
                result = self.run_script(value)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Rejected", result.stderr)


class ComposeFileTests(SimpleTestCase):
    def setUp(self):
        with open(DEPLOY_DIR / "compose.yaml") as fh:
            self.compose = yaml.safe_load(fh)

    def test_web_is_published_on_loopback_only_by_default(self):
        (port,) = self.compose["services"]["web"]["ports"]
        self.assertTrue(port.startswith("${JEEVES_WEB_BIND:-127.0.0.1:"), port)

    def test_only_web_publishes_a_port(self):
        published = {name for name, svc in self.compose["services"].items() if svc.get("ports")}
        self.assertEqual(published, {"web"})

    def test_only_web_joins_the_proxy_network_under_a_stable_alias(self):
        services = self.compose["services"]
        joined = {name for name, svc in services.items() if "proxy" in svc.get("networks", {})}
        self.assertEqual(joined, {"web"})
        self.assertEqual(services["web"]["networks"]["proxy"]["aliases"], ["jeeves-web"])
        self.assertTrue(self.compose["networks"]["proxy"]["external"])

    def test_database_password_is_required_not_defaulted(self):
        db_env = self.compose["services"]["db"]["environment"]
        self.assertIn(":?", db_env["POSTGRES_PASSWORD"])

    def test_web_and_worker_wait_for_migrations(self):
        for name in ("web", "worker"):
            with self.subTest(service=name):
                depends = self.compose["services"][name]["depends_on"]
                self.assertEqual(depends["migrate"]["condition"], "service_completed_successfully")


class StaticFilesTests(SimpleTestCase):
    def test_whitenoise_directly_after_security_middleware(self):
        middleware = settings.MIDDLEWARE
        index = middleware.index("django.middleware.security.SecurityMiddleware")
        self.assertEqual(middleware[index + 1], "whitenoise.middleware.WhiteNoiseMiddleware")


class RolloutConfirmationTests(SimpleTestCase):
    """deploy.sh confirms a rollout only after the smoke test (local docker/curl stubs)."""

    def setUp(self):
        import shutil
        import tempfile

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        origin, self.app = self.tmp / "origin", self.tmp / "app"
        self.origin = origin
        self.state = self.tmp / "state"
        self.env_file = self.tmp / "jeeves.env"
        self.env_file.write_text("SECRET_SENTINEL=do-not-print\nPOSTGRES_PASSWORD=x\n")
        self.log = self.tmp / "log"
        (origin / "deploy").mkdir(parents=True)
        shutil.copy(DEPLOY_DIR / "deploy.sh", origin / "deploy" / "deploy.sh")
        (origin / "deploy" / "compose.yaml").write_text("name: x\n")
        self.git("init", "-q", "-b", "main", str(origin))
        self.git("-C", str(origin), "add", "-A")
        self.git("-C", str(origin), "commit", "-q", "-m", "first")
        self.sha = self.git("-C", str(origin), "rev-parse", "HEAD")
        self.git("clone", "-q", str(origin), str(self.app))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            'case " $* " in\n'
            '  *" config --environment "*)\n'
            '    echo "SECRET_SENTINEL=do-not-print"\n'
            '    echo "JEEVES_PULL_STATE_DIR=${JEEVES_PULL_STATE_DIR:-$STUB_COMPOSE_STATE}";;\n'
            '  *" ps --all -q web "*) [ -z "$STUB_ACTIVE_STATE" ] || echo active-web;;\n'
            '  *" inspect --format "*" active-web "*) printf "%s\\n" "$STUB_ACTIVE_STATE";;\n'
            f'  *" up -d --remove-orphans --wait "*) if [ -e "{self.state}/rollout-confirmed" ];'
            f" then echo present >> {self.log}; else echo absent >> {self.log}; fi;"
            ' [ -n "$STUB_UP_FAIL" ] && exit 1;;\n'
            '  *" port web "*) echo 127.0.0.1:1;;\n'
            '  *" build "*) echo "tag=$JEEVES_REVISION" >> ' + str(self.log) + ";;\n"
            "esac\nexit 0\n"
        )
        curl = bin_dir / "curl"
        curl.write_text('#!/bin/sh\necho "${STUB_CURL:-200}"\nexit "${STUB_CURL_EXIT:-0}"\n')
        sleep = bin_dir / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        for stub in (docker, curl, sleep):
            stub.chmod(0o755)
        self.bin = bin_dir

    def git(self, *args):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        return subprocess.run(
            ["git", *args], env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def deploy(self, ref="main", **extra):
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "JEEVES_APP_DIR": str(self.app),
            "JEEVES_ENV_FILE": str(self.env_file),
            "JEEVES_PULL_STATE_DIR": str(self.state),
            **extra,
        }
        env.pop("JEEVES_DEPLOY_LOCK_HELD", None)
        env.pop("JEEVES_DEPLOY_REEXEC", None)
        return subprocess.run(
            ["bash", str(DEPLOY_DIR / "deploy.sh"), ref],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_marker_is_cleared_before_replacement_and_written_after_smoke_test(self):
        self.state.mkdir()
        (self.state / "rollout-confirmed").write_text("old\n")
        (self.state / "deployed").write_text("keep\n")
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("absent", self.log.read_text())
        self.assertEqual((self.state / "rollout-confirmed").read_text().strip(), self.sha)
        self.assertEqual((self.state / "deployed").read_text(), "keep\n")
        self.assertIn(f"tag={self.sha[:12]}", self.log.read_text())
        self.assertNotIn("do-not-print", result.stdout + result.stderr)

    def test_failed_smoke_test_or_startup_leaves_no_confirmation(self):
        self.state.mkdir()
        marker = self.state / "rollout-confirmed"
        for failure in ({"STUB_CURL": "500"}, {"STUB_CURL_EXIT": "18"}, {"STUB_UP_FAIL": "1"}):
            with self.subTest(failure=failure):
                marker.write_text("old\n")
                self.assertNotEqual(self.deploy(**failure).returncode, 0)
                self.assertFalse(marker.exists())

    def test_quoted_override_uses_compose_path_and_invalidates_previous_mount(self):
        old_state = self.tmp / "previous"
        old_state.mkdir()
        old_marker = old_state / "rollout-confirmed"
        old_marker.write_text("previous\n")
        self.env_file.write_text(f'JEEVES_PULL_STATE_DIR="{self.state}"\nPOSTGRES_PASSWORD=x\n')
        result = self.deploy(
            JEEVES_PULL_STATE_DIR="",
            STUB_COMPOSE_STATE=str(self.state),
            STUB_ACTIVE_STATE=str(old_state),
            STUB_UP_FAIL="1",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("absent", self.log.read_text())
        self.assertFalse(old_marker.exists())

        result = self.deploy(JEEVES_PULL_STATE_DIR="", STUB_COMPOSE_STATE=str(self.state))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / "rollout-confirmed").read_text().strip(), self.sha)
        self.assertNotIn("do-not-print", result.stdout + result.stderr)

    def test_rollback_to_older_script_invalidates_active_marker_before_handoff(self):
        self.state.mkdir()
        marker = self.state / "rollout-confirmed"
        marker.write_text(f"{self.sha}\n")
        old_script = self.origin / "deploy" / "deploy.sh"
        old_script.write_text('#!/bin/sh\necho "old deploy script"\nexit 3\n')
        self.git("-C", str(self.origin), "commit", "-qam", "old deploy script")
        target = self.git("-C", str(self.origin), "rev-parse", "HEAD")

        result = self.deploy(target, STUB_ACTIVE_STATE=str(self.state))
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("old deploy script", result.stdout)
        self.assertFalse(marker.exists())


class PullDeploymentTests(SimpleTestCase):
    """deploy-pull.sh follows the branch "stable" and deploys each revision once (ADR 0070)."""

    def setUp(self):
        import tempfile

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.origin = self.tmp / "origin"
        self.app = self.tmp / "app"
        self.state = self.tmp / "state"
        self.env_file = self.tmp / "jeeves.env"
        self.env_file.write_text("JEEVES_PULL_REF=stable\n")
        self.calls = self.tmp / "calls"
        self.stub = self.tmp / "deploy.sh"
        # Records the ref it was called with; exits with the code in STUB_EXIT.
        self.stub.write_text(f'#!/bin/sh\necho "$1" >> {self.calls}\nexit "${{STUB_EXIT:-0}}"\n')
        self.stub.chmod(0o755)
        self.git("init", "-q", "-b", "main", str(self.origin))
        self.first = self.commit("first")
        self.git("-C", str(self.origin), "branch", "stable")
        self.git("clone", "-q", str(self.origin), str(self.app))

    def git(self, *args):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        return subprocess.run(
            ["git", *args], env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, message):
        self.git("-C", str(self.origin), "commit", "-q", "--allow-empty", "-m", message)
        return self.git("-C", str(self.origin), "rev-parse", "HEAD")

    def move_stable(self, sha):
        self.git("-C", str(self.origin), "branch", "-f", "stable", sha)

    def pull(self, stub_exit=0):
        env = {
            **os.environ,
            "JEEVES_APP_DIR": str(self.app),
            "JEEVES_ENV_FILE": str(self.env_file),
            "JEEVES_PULL_STATE_DIR": str(self.state),
            "JEEVES_DEPLOY_SCRIPT": str(self.stub),
            "STUB_EXIT": str(stub_exit),
        }
        return subprocess.run(
            ["bash", str(DEPLOY_DIR / "deploy-pull.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def deployed_refs(self):
        return self.calls.read_text().split() if self.calls.exists() else []

    def test_deploys_stable_once(self):
        self.assertEqual(self.pull().returncode, 0)
        self.assertEqual(self.pull().returncode, 0)
        self.assertEqual(self.deployed_refs(), [self.first])

    def test_follows_stable_not_main(self):
        self.pull()
        self.commit("untested on main")
        self.pull()
        self.assertEqual(self.deployed_refs(), [self.first])
        second = self.git("-C", str(self.origin), "rev-parse", "main")
        self.move_stable(second)
        self.pull()
        self.assertEqual(self.deployed_refs(), [self.first, second])

    def test_failed_revision_is_not_retried_but_a_newer_one_is(self):
        result = self.pull(stub_exit=3)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.pull().returncode, 0)
        self.assertEqual(self.deployed_refs(), [self.first])
        newer = self.commit("fix")
        self.move_stable(newer)
        self.pull()
        self.assertEqual(self.deployed_refs(), [self.first, newer])

    def test_soak_time_delays_a_new_revision(self):
        self.env_file.write_text("JEEVES_PULL_REF=stable\nJEEVES_PULL_SOAK_MINUTES=60\n")
        self.pull()
        self.pull()
        self.assertEqual(self.deployed_refs(), [])
        # Seen more than an hour ago: deployed now.
        (self.state / "pending").write_text(f"{self.first} 0\n")
        self.pull()
        self.assertEqual(self.deployed_refs(), [self.first])

    def test_paused_pulls_nothing(self):
        self.state.mkdir()
        (self.state / "paused").touch()
        self.assertEqual(self.pull().returncode, 0)
        self.assertEqual(self.deployed_refs(), [])

    def test_rejects_an_invalid_ref_or_soak_time(self):
        for content in ("JEEVES_PULL_REF=--upload-pack=id\n", "JEEVES_PULL_SOAK_MINUTES=1h\n"):
            with self.subTest(content=content):
                self.env_file.write_text(content)
                self.assertEqual(self.pull().returncode, 2)
                self.assertEqual(self.deployed_refs(), [])
