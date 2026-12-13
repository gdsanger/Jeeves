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
