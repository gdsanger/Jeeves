"""Contract tests for project-wide invariants (named after the rule, see CLAUDE.md)."""

from django.conf import settings
from django.test import SimpleTestCase


class BackgroundJobTimeoutNestingContract(SimpleTestCase):
    """HTTP timeout x attempts < task timeout < Q_CLUSTER['retry'] (ADR 0002)."""

    def test_retry_exceeds_every_allowed_task_timeout(self):
        q = settings.Q_CLUSTER
        self.assertGreater(q["retry"], q["timeout"])
        self.assertGreater(q["retry"], settings.LLM_TASK_TIMEOUT_MAX)


class LanguageContract(SimpleTestCase):
    """UI ships German only; code stays English (ADR 0008)."""

    def test_only_german_is_shipped(self):
        self.assertEqual(settings.LANGUAGE_CODE, "de")
        self.assertEqual([code for code, _ in settings.LANGUAGES], ["de"])
        self.assertTrue(settings.USE_I18N)

    def test_business_time_zone_is_berlin(self):
        self.assertEqual(settings.TIME_ZONE, "Europe/Berlin")
        self.assertTrue(settings.USE_TZ)


class BinaryDataNotInDatabaseContract(SimpleTestCase):
    """Files go to object storage or filesystem, never into PostgreSQL (ADR 0014)."""

    def test_default_storage_is_not_database(self):
        backend = settings.STORAGES["default"]["BACKEND"]
        self.assertIn(
            backend,
            {
                "storages.backends.s3.S3Storage",
                "django.core.files.storage.FileSystemStorage",
            },
        )


class AiHttpTimeoutNestingContract(SimpleTestCase):
    """AI HTTP timeout x attempts < LLM_TASK_TIMEOUT_MAX < Q_CLUSTER['retry'] (ADR 0002/0016)."""

    def test_ai_http_attempts_fit_into_the_task_timeout(self):
        attempts = settings.JEEVES_AI_MAX_RETRIES + 1
        self.assertLess(settings.JEEVES_AI_HTTP_TIMEOUT * attempts, settings.LLM_TASK_TIMEOUT_MAX)
