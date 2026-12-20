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


class ErrorReportsCarryMetadataOnlyContract(SimpleTestCase):
    """Sentry collects no content: no bodies, prompts, results or frame variables (ADR 0039)."""

    def test_every_content_category_is_switched_off(self):
        from config.sentry import DATA_COLLECTION

        self.assertIs(DATA_COLLECTION["user_info"], False)
        self.assertIs(DATA_COLLECTION["stack_frame_variables"], False)
        self.assertIs(DATA_COLLECTION["database_query_data"], False)
        self.assertIs(DATA_COLLECTION["queues"], False)
        self.assertEqual(DATA_COLLECTION["http_bodies"], [])
        self.assertEqual(DATA_COLLECTION["gen_ai"], {"inputs": False, "outputs": False})
        self.assertEqual(DATA_COLLECTION["mcp"], {"inputs": False, "outputs": False})
        self.assertEqual(DATA_COLLECTION["graphql"], {"document": False, "variables": False})
        for key in ("cookies", "url_query_params"):
            self.assertEqual(DATA_COLLECTION[key], {"mode": "off"})
        self.assertEqual(DATA_COLLECTION["http_headers"], {"request": {"mode": "off"}})

    def test_dsn_comes_from_the_environment_only(self):
        self.assertEqual(settings.SENTRY_DSN, "")
        self.assertEqual(settings.SENTRY_TRACES_SAMPLE_RATE, 0.0)


class BackupTimeoutNestingContract(SimpleTestCase):
    """Backup: 2 x step timeout + upload budget < task timeout < Q_CLUSTER['retry'] (ADR 0044)."""

    def test_backup_steps_fit_into_its_task_timeout(self):
        steps = 2 * settings.JEEVES_BACKUP_STEP_TIMEOUT + settings.JEEVES_BACKUP_UPLOAD_BUDGET
        self.assertLess(steps, settings.JEEVES_BACKUP_TASK_TIMEOUT)
        self.assertLess(settings.JEEVES_BACKUP_TASK_TIMEOUT, settings.Q_CLUSTER["retry"])
        self.assertLessEqual(settings.JEEVES_BACKUP_TASK_TIMEOUT, settings.LLM_TASK_TIMEOUT_MAX)


class BackupNeverPlaintextByAccidentContract(SimpleTestCase):
    """A backup without an age recipient runs only when allowed on purpose (ADR 0044)."""

    def test_unencrypted_is_off_by_default(self):
        self.assertFalse(settings.JEEVES_BACKUP_ALLOW_UNENCRYPTED)


class CodeResearchTimeoutNestingContract(SimpleTestCase):
    """Code research: clone + session timeout < LLM_TASK_TIMEOUT_MAX < Q retry (ADR 0057)."""

    def test_research_fits_into_the_task_timeout(self):
        steps = (
            settings.JEEVES_CODE_RESEARCH_CLONE_TIMEOUT
            + settings.JEEVES_CODE_RESEARCH_HISTORY_TIMEOUT
            + settings.JEEVES_CODE_RESEARCH_TIMEOUT
            + settings.JEEVES_CODE_RESEARCH_KILL_GRACE
        )
        self.assertLess(steps, settings.LLM_TASK_TIMEOUT_MAX)
        self.assertLess(settings.LLM_TASK_TIMEOUT_MAX, settings.Q_CLUSTER["retry"])


class SuggestionRankingOnlyJudgesDeclaredCandidatesContract(SimpleTestCase):
    """A model only ranks the skills declared for an element and says how well each fits; it
    never adds a skill, sets inputs or starts one (ADR 0027, ADR 0067)."""

    def test_the_suggestion_skill_writes_nothing_and_returns_only_a_ranking(self):
        import yaml

        path = settings.BASE_DIR / "skills" / settings.JEEVES_SUGGESTION_SKILL / "jeeves.yaml"
        meta = yaml.safe_load(path.read_text())
        self.assertFalse(meta.get("actions"))
        entry = meta["result_schema"]["properties"]["ranking"]["items"]
        self.assertEqual(set(entry["properties"]), {"skill", "fit", "reason"})
        self.assertIs(entry["additionalProperties"], False)
        self.assertEqual(entry["properties"]["fit"]["enum"], ["good", "possible", "unlikely"])


class PushTimeoutNestingContract(SimpleTestCase):
    """A push run calls each device once per kind and never retries; all calls stay inside the
    short cluster timeout (ADR 0082)."""

    def test_devices_times_kinds_times_http_timeout_below_cluster_timeout(self):
        calls = settings.JEEVES_PUSH_MAX_DEVICES * 3
        self.assertLess(calls * settings.JEEVES_PUSH_HTTP_TIMEOUT, settings.Q_CLUSTER["timeout"])


class BudgetReservationContract(SimpleTestCase):
    """Strict budget mode (ADR 0114): off by default, reservations are written in one place, and
    a reservation is only called stale after every task timeout."""

    def test_observation_is_the_default_mode(self):
        self.assertEqual(settings.JEEVES_AI_BUDGET_MODE, "observe")

    def test_a_reservation_goes_stale_only_after_the_longest_task_timeout(self):
        stale = settings.JEEVES_AI_RESERVATION_STALE_MINUTES * 60
        self.assertGreater(stale, settings.LLM_TASK_TIMEOUT_MAX)

    def test_reservations_are_written_only_by_the_budget_module(self):
        offenders = [
            str(path.relative_to(settings.BASE_DIR))
            for path in (settings.BASE_DIR / "jeeves").rglob("*.py")
            if "BudgetReservation.objects.create" in path.read_text()
            and path.name != "budget.py"
            and not path.name.startswith("test")
        ]
        self.assertEqual(offenders, [])


class WebResearchTimeoutContract(SimpleTestCase):
    """A web research round fits one agent step (ADR 0087): the round budget, one more page
    (with its redirects, each with robots.txt) and one search started just before the budget
    ends, plus the skill's model call with all attempts, stay below LLM_TASK_TIMEOUT_MAX."""

    def test_round_fits_into_the_task_timeout(self):
        page = (settings.JEEVES_WEB_MAX_REDIRECTS + 1) * (
            settings.JEEVES_WEB_ROBOTS_TIMEOUT + settings.JEEVES_WEB_FETCH_TIMEOUT
        )
        model = settings.JEEVES_AI_HTTP_TIMEOUT * (settings.JEEVES_AI_MAX_RETRIES + 1)
        total = (
            settings.JEEVES_WEB_ROUND_BUDGET_SECONDS
            + page
            + settings.JEEVES_WEB_SEARCH_TIMEOUT
            + model
        )
        self.assertLess(total, settings.LLM_TASK_TIMEOUT_MAX)
