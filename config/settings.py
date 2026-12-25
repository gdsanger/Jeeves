"""Django settings for Jeeves.

All environment-dependent values come from the environment (or a local ``.env``).
"""

from pathlib import Path

import environ

from config.sentry import init_sentry

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
)
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY", default="insecure-dev-key-only")
DEBUG = env("DJANGO_DEBUG")
ALLOWED_HOSTS = env("DJANGO_ALLOWED_HOSTS")

JEEVES_APPS = [
    "jeeves.core",
    "jeeves.audit",
    "jeeves.ai",
    "jeeves.connections",
    "jeeves.storage",
    "jeeves.rules",
    "jeeves.approvals",
    "jeeves.context",
    "jeeves.memory",
    "jeeves.documents",
    "jeeves.skills",
    "jeeves.agents",
    "jeeves.orchestration",
    "jeeves.api",
    "jeeves.mcp_server",
    "jeeves.web",
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "django_q",
    "oauth2_provider",
    *JEEVES_APPS,
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serves collected static files in the container (no separate file server, ADR 0031).
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "jeeves.web.context_processors.autonomy",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# PostgreSQL only (pgvector). SQLite is not a supported fallback.
DATABASES = {
    "default": env.db("DATABASE_URL", default="postgres://jeeves:jeeves@localhost:5432/jeeves"),
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Language: code and identifiers in English, UI in German (ADR 0008).
# All UI strings are marked for gettext; only German is shipped.
LANGUAGE_CODE = "de"
LANGUAGES = [("de", "Deutsch")]
LOCALE_PATHS = [BASE_DIR / "locale"]
USE_I18N = True

# Store in UTC, use Europe/Berlin for business logic and display (timezone.localdate()).
TIME_ZONE = "Europe/Berlin"
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# The container image collects static files at build time and serves them with WhiteNoise
# (hashed names, long cache headers). Development and tests keep the plain backend, which
# needs no manifest.
STATICFILES_BACKEND = env(
    "JEEVES_STATICFILES_BACKEND",
    default="django.contrib.staticfiles.storage.StaticFilesStorage",
)

# Object storage: shared S3 of KiGis with a dedicated bucket/prefix (ADR 0014).
# Binary data never goes into PostgreSQL.
JEEVES_S3_BUCKET = env("JEEVES_S3_BUCKET", default="")
if JEEVES_S3_BUCKET:
    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": JEEVES_S3_BUCKET,
                "location": env("JEEVES_S3_PREFIX", default="jeeves/"),
                "endpoint_url": env("JEEVES_S3_ENDPOINT_URL", default=None) or None,
                "region_name": env("JEEVES_S3_REGION", default=None) or None,
                "default_acl": None,
                "querystring_auth": True,
                "file_overwrite": False,
            },
        },
        "staticfiles": {"BACKEND": STATICFILES_BACKEND},
    }
else:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": BASE_DIR / "media"},
        },
        "staticfiles": {"BACKEND": STATICFILES_BACKEND},
    }

# Database backup (ADR 0044): pg_dump in the worker, age-encrypted, to S3 under its own prefix.
# Defaults to the uploads bucket; own credentials (put, list, get, delete on the prefix only)
# are recommended. Without a bucket the backup is off.
JEEVES_BACKUP_S3_BUCKET = env("JEEVES_BACKUP_S3_BUCKET", default=JEEVES_S3_BUCKET)
JEEVES_BACKUP_S3_PREFIX = env("JEEVES_BACKUP_S3_PREFIX", default="jeeves/backups/")
JEEVES_BACKUP_S3_ENDPOINT_URL = env(
    "JEEVES_BACKUP_S3_ENDPOINT_URL", default=env("JEEVES_S3_ENDPOINT_URL", default="")
)
JEEVES_BACKUP_S3_REGION = env(
    "JEEVES_BACKUP_S3_REGION", default=env("JEEVES_S3_REGION", default="")
)
# Empty: boto3's default chain (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, as for uploads).
JEEVES_BACKUP_S3_ACCESS_KEY_ID = env("JEEVES_BACKUP_S3_ACCESS_KEY_ID", default="")
JEEVES_BACKUP_S3_SECRET_ACCESS_KEY = env("JEEVES_BACKUP_S3_SECRET_ACCESS_KEY", default="")
# age public keys (age1…). The box holds only these; the private key stays offline.
JEEVES_BACKUP_AGE_RECIPIENTS = env.list("JEEVES_BACKUP_AGE_RECIPIENTS", default=[])
# Without a recipient the backup refuses to run unless this is set on purpose.
JEEVES_BACKUP_ALLOW_UNENCRYPTED = env.bool("JEEVES_BACKUP_ALLOW_UNENCRYPTED", default=False)
JEEVES_BACKUP_CRON = env("JEEVES_BACKUP_CRON", default="30 3 * * *")  # Europe/Berlin
JEEVES_BACKUP_KEEP_DAILY = env.int("JEEVES_BACKUP_KEEP_DAILY", default=14)
JEEVES_BACKUP_KEEP_WEEKLY = env.int("JEEVES_BACKUP_KEEP_WEEKLY", default=8)
# Off when an S3 lifecycle rule expires old backups and the key may not delete (ADR 0044).
JEEVES_BACKUP_PRUNE = env.bool("JEEVES_BACKUP_PRUNE", default=True)
# Own task timeout (schedule q_options). Rule: 2 x step + upload budget < task < retry.
JEEVES_BACKUP_STEP_TIMEOUT = 60 * 5
JEEVES_BACKUP_UPLOAD_BUDGET = 60 * 8
JEEVES_BACKUP_TASK_TIMEOUT = 60 * 20
# The systems panel shows the backup yellow when the last success is older than this.
JEEVES_BACKUP_STALE_HOURS = 36

# Background jobs: django-q2, no cron jobs (ADR 0002).
# Rule: HTTP timeout x attempts < task timeout < Q_CLUSTER["retry"].
# The cluster default timeout is deliberately short; LLM jobs pass their own,
# larger timeout via async_task(..., timeout=...). LLM_TASK_TIMEOUT_MAX is the
# upper bound any such job may use. Guarded by a contract test.
LLM_TASK_TIMEOUT_MAX = 60 * 30
Q_CLUSTER = {
    "name": "jeeves",
    "orm": "default",
    "workers": 2,
    "timeout": 120,
    "retry": LLM_TASK_TIMEOUT_MAX + 300,
    "max_attempts": 1,
    "catch_up": False,
}

# Principal: Jeeves serves a single user (ADR 0003). Autonomous runs act
# "on behalf of" this account.
JEEVES_PRINCIPAL_USERNAME = env("JEEVES_PRINCIPAL_USERNAME", default="christian")

# Secrets of connections are encrypted with Fernet (ADR 0017). Comma-separated
# list: the first key encrypts, all keys decrypt (rotation).
JEEVES_ENCRYPTION_KEYS = env.list("JEEVES_ENCRYPTION_KEYS", default=[])

# AI gateway (ADR 0016). API keys live in the environment, not in the database:
# jeeves.ai must not import jeeves.connections (same layer).
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", default="")
JEEVES_EMBEDDINGS_BASE_URL = env("JEEVES_EMBEDDINGS_BASE_URL", default="")
JEEVES_EMBEDDINGS_API_KEY = env("JEEVES_EMBEDDINGS_API_KEY", default="")
# Embedding model in the price table (provider "embeddings", ADR 0021). A change means re-index.
JEEVES_EMBEDDINGS_MODEL = env("JEEVES_EMBEDDINGS_MODEL", default="bge-m3")
# One embedding batch must fit, together with the reindex budget, inside the short cluster
# timeout of scheduled jobs (contract test).
JEEVES_EMBEDDINGS_HTTP_TIMEOUT = 45
# Most characters of a source's text handed to a skill (ADR 0028).
JEEVES_CONTEXT_TEXT_MAX_CHARS = 60_000
JEEVES_OUTLINE_FULL_SYNC_HOURS = 24
# GitHub wiki pages (docs/wiki) and issues as context sources (ADR 0105), schedule
# ``jeeves:sync-github``. The sync runs with the short cluster timeout: no new request once the
# budget is spent; budget plus one request stays below the cluster timeout (contract test).
JEEVES_GITHUB_SYNC_MINUTES = env.int("JEEVES_GITHUB_SYNC_MINUTES", default=15)
JEEVES_GITHUB_SYNC_BUDGET_SECONDS = 45
JEEVES_GITHUB_HTTP_TIMEOUT = 20
JEEVES_GITHUB_FULL_SYNC_HOURS = 24
# Comments of one issue that go into its text (the first page holds at most 100).
JEEVES_GITHUB_COMMENTS_MAX = 50
# Connection (kind "gh_issues", own token with Issues: read and write) that creates GitHub
# issues for support cases and todos whose rule names GitHub as target (ADR 0106).
JEEVES_GITHUB_ISSUES_CONNECTION = env("JEEVES_GITHUB_ISSUES_CONNECTION", default="github-issues")
# Destination for Jeeves's own improvement issues. An empty value disables the handoff.
JEEVES_IMPROVEMENT_GITHUB_REPO = env("JEEVES_IMPROVEMENT_GITHUB_REPO", default="")
# Images and scans without a text layer are read by this skill through the AI gateway
# (ADR 0047). Empty switches vision off; model and effort are chosen in the skill.
JEEVES_VISION_SKILL = env("JEEVES_VISION_SKILL", default="read-image")
# Long edge in pixels an image is scaled down to before it goes to a model.
JEEVES_VISION_MAX_EDGE = 1568
# Scanned PDFs with more pages are not sent (cost; a few thousand tokens per page).
JEEVES_VISION_MAX_PDF_PAGES = env.int("JEEVES_VISION_MAX_PDF_PAGES", default=20)
# Scheduled jobs run with the short cluster timeout; reindexing stops well before it.
JEEVES_REINDEX_BUDGET_SECONDS = 60
# Relevance shown per search hit (ADR 0064): the cosine similarity of the query's embedding is
# stretched between floor (0 %) and ceiling (100 %); hits below the weak line are folded away.
JEEVES_SEARCH_SIMILARITY_FLOOR = env.float("JEEVES_SEARCH_SIMILARITY_FLOOR", default=0.35)
JEEVES_SEARCH_SIMILARITY_CEILING = env.float("JEEVES_SEARCH_SIMILARITY_CEILING", default=0.75)
JEEVES_SEARCH_WEAK_BELOW = env.int("JEEVES_SEARCH_WEAK_BELOW", default=40)
# Global search (ADR 0095): a confirmed fact counts as a hit by meaning from this cosine on, and
# each area of the app lists at most this many hits.
JEEVES_GLOBAL_SEARCH_FACT_SIMILARITY = env.float(
    "JEEVES_GLOBAL_SEARCH_FACT_SIMILARITY", default=0.55
)
JEEVES_GLOBAL_SEARCH_PER_AREA = env.int("JEEVES_GLOBAL_SEARCH_PER_AREA", default=5)
JEEVES_EXPERIENCE_WINDOW_DAYS = 90
# Rule suggestions from repeated decisions (ADR 0127): defaults until the person sets their own
# thresholds in the app (Leitstand -> Vorschläge aus deinen Entscheidungen).
JEEVES_LEARNING_WINDOW_DAYS = env.int("JEEVES_LEARNING_WINDOW_DAYS", default=90)
JEEVES_LEARNING_MIN_DECISIONS = env.int("JEEVES_LEARNING_MIN_DECISIONS", default=10)
JEEVES_LEARNING_MIN_AGREEMENT = env.float("JEEVES_LEARNING_MIN_AGREEMENT", default=0.9)
# Health checks of Jeeves itself (ADR 0081), schedule jeeves:health. The interval also decides
# when the dashboard calls the checks themselves stuck (3 intervals without a run).
JEEVES_HEALTH_INTERVAL_MINUTES = 10
JEEVES_HEALTH_MAIL_STALE_MINUTES = env.int("JEEVES_HEALTH_MAIL_STALE_MINUTES", default=30)
JEEVES_HEALTH_WATCH_STALE_MINUTES = env.int("JEEVES_HEALTH_WATCH_STALE_MINUTES", default=30)
JEEVES_HEALTH_EMBED_STALE_MINUTES = env.int("JEEVES_HEALTH_EMBED_STALE_MINUTES", default=60)
JEEVES_HEALTH_PULL_STALE_MINUTES = env.int("JEEVES_HEALTH_PULL_STALE_MINUTES", default=60)
JEEVES_HEALTH_LIMIT_WARN_PERCENT = env.int("JEEVES_HEALTH_LIMIT_WARN_PERCENT", default=80)
JEEVES_HEALTH_BUDGET_WARN_PERCENT = env.int("JEEVES_HEALTH_BUDGET_WARN_PERCENT", default=90)
JEEVES_HEALTH_FAILURE_WINDOW_HOURS = 2
JEEVES_HEALTH_FAILURES_ERROR = 3
# State files of the pull deployment (ADR 0070), mounted read-only by deploy/compose.yaml.
JEEVES_DEPLOY_STATE_DIR = env("JEEVES_DEPLOY_STATE_DIR", default="/run/jeeves/deploy-state")
# Revision the image was built from (Dockerfile build argument).
JEEVES_REVISION = env("JEEVES_REVISION", default="")
JEEVES_MEMORY_MAX_FACTS_IN_PROMPT = 30
# Two facts count as the same (ADR 0050): cosine similarity of their embeddings, or, where one
# has none, the share of the shorter fact's words that the other contains.
JEEVES_MEMORY_SIMILAR_COSINE = 0.88
JEEVES_MEMORY_SIMILAR_WORDS = 0.8
JEEVES_AI_MONTHLY_BUDGET_EUR = env.str("JEEVES_AI_MONTHLY_BUDGET_EUR", default="50")
# Provider prices in USD are converted with this rate. Maintained by hand.
JEEVES_USD_EUR_RATE = env.str("JEEVES_USD_EUR_RATE", default="0.86")
# HTTP timeout x attempts must stay below LLM_TASK_TIMEOUT_MAX (contract test).
JEEVES_AI_HTTP_TIMEOUT = 540
JEEVES_AI_MAX_RETRIES = 2
# Budget reservations (ADR 0114). ``observe`` keeps the guard of ADR 0016 (a call is refused once
# the booked month reaches the budget). ``strict`` reserves a conservative upper bound of every
# call before the provider is reached and refuses what it cannot bound.
JEEVES_AI_BUDGET_MODE = env.str("JEEVES_AI_BUDGET_MODE", default="observe")
# Verified provider ceilings in EUR per operation, including retries, tools and fallbacks.
# Key: "provider/model/kind". A token heuristic alone cannot guarantee a paid model's cost.
JEEVES_AI_VERIFIED_CAPS_EUR = env.json("JEEVES_AI_VERIFIED_CAPS_EUR", default={})
# Strict mode only; 0 switches a limit off. Daily: booked + reserved of one Berlin day. Per job:
# one task including child runs (otherwise one run). Background share: fraction of the month
# available to autonomous tasks and calls made inside ``gateway.background()``.
JEEVES_AI_DAILY_BUDGET_EUR = env.str("JEEVES_AI_DAILY_BUDGET_EUR", default="0")
JEEVES_AI_JOB_LIMIT_EUR = env.str("JEEVES_AI_JOB_LIMIT_EUR", default="0")
JEEVES_AI_BACKGROUND_SHARE_PERCENT = env.int("JEEVES_AI_BACKGROUND_SHARE_PERCENT", default=0)
# Attachment estimates: an image counts this many tokens, a PDF
# its byte size but at most this many tokens.
JEEVES_AI_IMAGE_TOKENS = env.int("JEEVES_AI_IMAGE_TOKENS", default=5000)
JEEVES_AI_PDF_TOKENS_MAX = env.int("JEEVES_AI_PDF_TOKENS_MAX", default=300000)
# A reservation still active after this long belongs to a lost worker and counts as uncertain
# until reconciled. Must exceed LLM_TASK_TIMEOUT_MAX (contract test).
JEEVES_AI_RESERVATION_STALE_MINUTES = 45

# Skill definitions: files in this repository (ADR 0009).
JEEVES_SKILLS_DIR = env("JEEVES_SKILLS_DIR", default=str(BASE_DIR / "skills"))
# Skills switched off in this instance (ADR 0063): comma-separated names. A disabled skill is
# not offered, not run and not chosen by an agent; its files stay in the repository.
JEEVES_SKILLS_DISABLED = env.list("JEEVES_SKILLS_DISABLED", default=[])
JEEVES_AGENTS_DIR = env("JEEVES_AGENTS_DIR", default=str(BASE_DIR / "agents"))
# The chat (ADR 0146): its model, and per message the tool steps and the cost limit. An empty
# model switches the chat off.
JEEVES_CHAT_PROVIDER = env("JEEVES_CHAT_PROVIDER", default="anthropic")
JEEVES_CHAT_MODEL = env("JEEVES_CHAT_MODEL", default="claude-sonnet-5-5")
JEEVES_CHAT_EFFORT = env("JEEVES_CHAT_EFFORT", default="low")
JEEVES_CHAT_MAX_TOKENS = env.int("JEEVES_CHAT_MAX_TOKENS", default=4096)
JEEVES_CHAT_MAX_STEPS = env.int("JEEVES_CHAT_MAX_STEPS", default=6)
JEEVES_CHAT_COST_LIMIT_EUR = env.float("JEEVES_CHAT_COST_LIMIT_EUR", default=0.30)
# Messages of the current conversation the model sees, and days a conversation is kept.
JEEVES_CHAT_WINDOW = env.int("JEEVES_CHAT_WINDOW", default=20)
JEEVES_CHAT_RETENTION_DAYS = env.int("JEEVES_CHAT_RETENTION_DAYS", default=90)
# Skill that orders upload suggestions (ADR 0027); empty disables ranking.
JEEVES_SUGGESTION_SKILL = env("JEEVES_SUGGESTION_SKILL", default="suggest-skills")
# How long the dock waits for Jeeves to read and rank an upload before it shows the offers
# unranked (ADR 0094): a held or stuck reading must not hide them for good.
JEEVES_SUGGESTION_WAIT_SECONDS = env.int("JEEVES_SUGGESTION_WAIT_SECONDS", default=180)
# Skill that reads the fields of an upload to archive (ADR 0145): code archives it in any case.
JEEVES_ARCHIVE_SKILL = env("JEEVES_ARCHIVE_SKILL", default="archive")
# Skill that qualifies a newly captured todo (ADR 0042); empty disables qualification.
JEEVES_TODO_QUALIFY_SKILL = env("JEEVES_TODO_QUALIFY_SKILL", default="qualify-todo")
# The "Info" list (ADR 0062): mails the triage sorted as information, from the last days.
JEEVES_INFO_TRIAGE_SKILL = env("JEEVES_INFO_TRIAGE_SKILL", default="triage-mail")
JEEVES_INFO_DAYS = env.int("JEEVES_INFO_DAYS", default=14)
# Skill that writes a reminder mail for a todo as an Outlook draft (ADR 0055).
JEEVES_TODO_REMINDER_SKILL = env("JEEVES_TODO_REMINDER_SKILL", default="todo-reminder-mail")
# Following up on sent mail without an answer (ADR 0079): days until the reminder (a weekend
# moves it to the Monday) and the skill that writes it; an empty skill switches drafting off.
JEEVES_FOLLOW_UP_DAYS = env.int("JEEVES_FOLLOW_UP_DAYS", default=5)
JEEVES_FOLLOW_UP_SKILL = env("JEEVES_FOLLOW_UP_SKILL", default="follow-up-mail")
# Social posts from the person's own website (ADR 0142): the skill that writes them, the MCP
# connection to Buffer that publishes them, and the days between two suggestions (a random
# number in this range, counted from the person's decision).
JEEVES_SOCIAL_SKILL = env("JEEVES_SOCIAL_SKILL", default="social-post")
JEEVES_SOCIAL_CONNECTION = env("JEEVES_SOCIAL_CONNECTION", default="buffer")
JEEVES_SOCIAL_DAYS_MIN = env.int("JEEVES_SOCIAL_DAYS_MIN", default=5)
JEEVES_SOCIAL_DAYS_MAX = env.int("JEEVES_SOCIAL_DAYS_MAX", default=9)
# Finds candidate promises in one mail, on a click (ADR 0120). Writes nothing.
JEEVES_COMMITMENT_SKILL = env("JEEVES_COMMITMENT_SKILL", default="extract-commitments")
# Support cases (ADR 0057): the skill that works out a source, and the read-only code research
# with the Claude Agent SDK. The research uses the API key above (not a subscription) and a
# read-only GitHub token from the connection with this slug (kind "github").
JEEVES_SUPPORT_SKILL = env("JEEVES_SUPPORT_SKILL", default="support-case")
# A support case follows its Agira issue (ADR 0097), schedule ``jeeves:support-agira``: one
# ``get_item`` read per followed case, the longest unread first, no new read once the budget is
# spent. Budget plus one read within the connection timeout stays below the cluster timeout
# (contract test). Closed cases are followed until their issue is closed, at most this many days.
JEEVES_SUPPORT_AGIRA_INTERVAL_MINUTES = env.int("JEEVES_SUPPORT_AGIRA_INTERVAL_MINUTES", default=10)
JEEVES_SUPPORT_AGIRA_BUDGET_SECONDS = 40
JEEVES_SUPPORT_AGIRA_BATCH = 50
JEEVES_SUPPORT_AGIRA_DAYS = env.int("JEEVES_SUPPORT_AGIRA_DAYS", default=90)
# Writes skill drafts from a description in the Studio (ADR 0065); empty switches it off.
JEEVES_SKILL_AUTHOR_SKILL = env("JEEVES_SKILL_AUTHOR_SKILL", default="author-skill")
JEEVES_GITHUB_CONNECTION = env("JEEVES_GITHUB_CONNECTION", default="github")
JEEVES_CODE_RESEARCH_MODEL = env("JEEVES_CODE_RESEARCH_MODEL", default="claude-opus-5-5")
# High effort: a research is started by a click and should dig, not stop at the first file.
JEEVES_CODE_RESEARCH_EFFORT = env("JEEVES_CODE_RESEARCH_EFFORT", default="high")
# Hard cap per session (also bounded by the monthly budget left); a timed-out session is booked
# at this cap because its real usage is unknown.
JEEVES_CODE_RESEARCH_COST_LIMIT_EUR = env.str("JEEVES_CODE_RESEARCH_COST_LIMIT_EUR", default="2")
JEEVES_CODE_RESEARCH_MAX_TURNS = env.int("JEEVES_CODE_RESEARCH_MAX_TURNS", default=80)
# Commits of history in the clone, listed for the agent ("since the last update" questions).
JEEVES_CODE_RESEARCH_HISTORY_DEPTH = env.int("JEEVES_CODE_RESEARCH_HISTORY_DEPTH", default=30)
# Clone, history and session timeouts together must stay below LLM_TASK_TIMEOUT_MAX (contract test).
JEEVES_CODE_RESEARCH_CLONE_TIMEOUT = 120
JEEVES_CODE_RESEARCH_HISTORY_TIMEOUT = 30
JEEVES_CODE_RESEARCH_TIMEOUT = 20 * 60
# Seconds after the deadline before the session thread is given up and the CLI killed.
JEEVES_CODE_RESEARCH_KILL_GRACE = 60
# Web research (ADR 0087): Brave Search through a connection of kind "web", pages fetched by
# code. A research round (searches + pages, each a single attempt) stops starting new requests
# after the budget; budget + one request + JEEVES_AI_HTTP_TIMEOUT x attempts stay below
# LLM_TASK_TIMEOUT_MAX (contract test).
JEEVES_WEB_CONNECTION = env("JEEVES_WEB_CONNECTION", default="web")
JEEVES_WEB_SEARCH_PROVIDER = "brave"
JEEVES_WEB_SEARCH_MODEL = "web-search"
JEEVES_WEB_SEARCH_TIMEOUT = 8
JEEVES_WEB_FETCH_TIMEOUT = 10
JEEVES_WEB_ROBOTS_TIMEOUT = 5
JEEVES_WEB_ROUND_BUDGET_SECONDS = 90
JEEVES_WEB_MAX_REDIRECTS = 3
JEEVES_WEB_PAGE_MAX_BYTES = 2 * 1024 * 1024
# Characters of a page the fetch reads (whole terms of service fit), and what one page may put
# into a prompt: a longer page goes in as excerpts around the round's search terms, chosen by
# code (ADR 0111).
JEEVES_WEB_PAGE_MAX_CHARS = env.int("JEEVES_WEB_PAGE_MAX_CHARS", default=150_000)
JEEVES_WEB_PAGE_PROMPT_CHARS = env.int("JEEVES_WEB_PAGE_PROMPT_CHARS", default=14_000)
# Per research round: queries the agent may ask for and pages read (default and ceiling).
JEEVES_WEB_QUERIES_PER_ROUND = 3
JEEVES_WEB_PAGES_PER_ROUND = env.int("JEEVES_WEB_PAGES_PER_ROUND", default=4)
JEEVES_WEB_PAGES_PER_ROUND_MAX = 6
JEEVES_WEB_ROUNDS_MAX = 8
# The agent that researches and the skills it uses (ADR 0087); an empty agent switches the
# research area off.
JEEVES_WEB_RESEARCH_AGENT = env("JEEVES_WEB_RESEARCH_AGENT", default="web-research")
JEEVES_WEB_RESEARCH_ROUND_SKILL = "web-research-round"
JEEVES_WEB_RESEARCH_REPORT_SKILL = "research-report"
# Matters ("Vorgänge", ADR 0065): how much of the items' text a skill on a matter gets (per item
# and in total), and how many earlier mails from the same sender are suggested at most.
JEEVES_MATTER_ITEM_MAX_CHARS = env.int("JEEVES_MATTER_ITEM_MAX_CHARS", default=6_000)
JEEVES_MATTER_PROMPT_MAX_CHARS = env.int("JEEVES_MATTER_PROMPT_MAX_CHARS", default=40_000)
JEEVES_MATTER_SENDER_SUGGESTIONS = env.int("JEEVES_MATTER_SENDER_SUGGESTIONS", default=20)
# Suggestion by topic (ADR 0076): a new mail is compared with the open matters once, after the
# delay (the triage hides noise first) and only within the days after its arrival. The closest
# matters at or above the similarity (cosine, BGE-M3) get it as a suggestion, at most this many.
# Budget + JEEVES_EMBEDDINGS_HTTP_TIMEOUT stay below Q_CLUSTER["timeout"] (contract test).
JEEVES_MATTER_TOPIC_MIN_SIMILARITY = env.float("JEEVES_MATTER_TOPIC_MIN_SIMILARITY", default=0.7)
JEEVES_MATTER_TOPIC_SUGGESTIONS = env.int("JEEVES_MATTER_TOPIC_SUGGESTIONS", default=2)
JEEVES_MATTER_TOPIC_DAYS = env.int("JEEVES_MATTER_TOPIC_DAYS", default=3)
JEEVES_MATTER_TOPIC_DELAY_MINUTES = env.int("JEEVES_MATTER_TOPIC_DELAY_MINUTES", default=15)
JEEVES_MATTER_TOPIC_TEXT_CHARS = 1500
JEEVES_MATTER_TOPIC_BATCH = 30
JEEVES_MATTER_TOPIC_BUDGET_SECONDS = 60
# The dashboard card "Vorgänge" lists mails attached by their thread within these days.
JEEVES_MATTER_BOARD_DAYS = env.int("JEEVES_MATTER_BOARD_DAYS", default=2)

# Orchestration (ADR 0026): a running task or agent run whose last sign of life is older than
# Q_CLUSTER["retry"] plus this margin counts as interrupted and is recovered.
JEEVES_RECOVERY_MARGIN_SECONDS = 120
# How often an interrupted task without a write is started again before it fails.
JEEVES_TASK_MAX_ATTEMPTS = 2

# Uploads larger than this are refused.
JEEVES_UPLOAD_MAX_BYTES = 25 * 1024 * 1024
# A file attached to a mail draft goes inline in one Graph request (ADR 0056); Graph refuses
# requests above about 4 MB, base64 adds a third.
JEEVES_MAIL_ATTACHMENT_MAX_BYTES = env.int("JEEVES_MAIL_ATTACHMENT_MAX_BYTES", default=3_000_000)
DATA_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024

# Behind a reverse proxy that terminates TLS (Caddy, nginx) on the Linux box (ADR 0031).
CSRF_TRUSTED_ORIGINS = env.list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[])
if env.bool("JEEVES_BEHIND_TLS_PROXY", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "web:home"
LOGOUT_REDIRECT_URL = "login"

# Proposals awaiting approval expire after this many days.
JEEVES_PROPOSAL_TTL_DAYS = 7

# Case worker (ADR 0101). Attempts per case: one attempt is one step (a skill, a context search,
# reading a source). Clamped to 5..10 in code; afterwards Christian takes over. The euro limit is
# only the agent's ``cost_limit_eur`` as a hidden emergency anchor.
JEEVES_CASE_MAX_ATTEMPTS = env.int("JEEVES_CASE_MAX_ATTEMPTS", default=8)
# An unclear run about a mail or file starts the case worker by itself (held while paused).
JEEVES_CASE_AUTOSTART = env.bool("JEEVES_CASE_AUTOSTART", default=True)
# Characters of a source the case worker reads in one step.
JEEVES_CASE_READ_MAX_CHARS = 8000
# Connections whose reading tools the case worker may not call itself (ADR 0102).
JEEVES_CASE_TOOL_EXCLUDE = env.list("JEEVES_CASE_TOOL_EXCLUDE", default=[])
# Code researches a case worker may start itself, per case (ADR 0102). 0 switches it off.
JEEVES_CASE_CODE_RESEARCH_MAX = env.int("JEEVES_CASE_CODE_RESEARCH_MAX", default=1)
# Web research rounds (skill web-research-round) a case worker may run per case (ADR 0109).
# Each round is also one attempt. 0 switches web search off for cases.
JEEVES_CASE_WEB_ROUNDS = env.int("JEEVES_CASE_WEB_ROUNDS", default=2)

# Microsoft Graph / MCP HTTP timeout in seconds.
JEEVES_CONNECTION_HTTP_TIMEOUT = 60
# Polling intervals in minutes of ``jeeves:notices`` and ``jeeves:calendar``; the freshness of a
# tile is judged against them (ADR 0113): two missed intervals make a source stale.
JEEVES_NOTICES_INTERVAL_MINUTES = 5
JEEVES_CALENDAR_INTERVAL_MINUTES = 5
# Calendar sync (ADR 0049), schedule ``jeeves:calendar``. One calendar read is a token request
# plus at most ``m365.EVENT_PAGES_MAX`` pages, each within this HTTP timeout; no new read starts
# once the budget is spent. Budget plus one read stays below the cluster timeout (contract test).
JEEVES_CALENDAR_HTTP_TIMEOUT = 10
JEEVES_CALENDAR_BUDGET_SECONDS = 50
# Days read from today on (today and tomorrow). Older entries are removed by the sync.
JEEVES_CALENDAR_DAYS = 2

# Morning briefing (ADR 0080), schedule ``jeeves:briefing``: built by code, no model call.
# Weekdays at 8 in Europe/Berlin by default.
JEEVES_BRIEFING_CRON = env("JEEVES_BRIEFING_CRON", default="0 8 * * 1-5")
# Mail the briefing to Christian himself, without approval: from this Jeeves mailbox (its
# address) to this one address, which must itself be one of Jeeves' mailboxes. Empty: no mail,
# the briefing is only in the app. The recipient defaults to the sending mailbox.
JEEVES_BRIEFING_MAILBOX = env("JEEVES_BRIEFING_MAILBOX", default="")
JEEVES_BRIEFING_MAIL_TO = env("JEEVES_BRIEFING_MAIL_TO", default="")

# Web push to the PWA (ADR 0082), schedule ``jeeves:push``. Off without a VAPID key pair;
# ``manage.py vapid_keys`` prints a new pair. The private key lives only in the environment.
JEEVES_VAPID_PUBLIC_KEY = env("JEEVES_VAPID_PUBLIC_KEY", default="")
JEEVES_VAPID_PRIVATE_KEY = env("JEEVES_VAPID_PRIVATE_KEY", default="")
# Contact the push services may use (RFC 8292 ``sub``), e.g. ``mailto:jeeves@example.org``.
JEEVES_VAPID_SUBJECT = env("JEEVES_VAPID_SUBJECT", default="")
JEEVES_PUSH_INTERVAL_MINUTES = 2
# Push services a subscription may point to; the endpoint comes from a browser, so anything
# else is refused (no requests to arbitrary hosts). A leading dot matches subdomains.
JEEVES_PUSH_HOSTS = env.list(
    "JEEVES_PUSH_HOSTS",
    default=[
        "fcm.googleapis.com",
        ".push.apple.com",
        ".push.services.mozilla.com",
        ".notify.windows.com",
    ],
)
# Quick capture (ADR 0124): files shared from another app reach Jeeves only once this is
# switched on, after the share target was tested on the actual phones. Text and links are
# shared to the capture page either way.
JEEVES_SHARE_FILES = env.bool("JEEVES_SHARE_FILES", default=False)
# One push is one HTTP call per device and kind, never retried. Devices x 3 kinds x timeout
# stay below Q_CLUSTER["timeout"] (contract test).
JEEVES_PUSH_HTTP_TIMEOUT = 3
JEEVES_PUSH_MAX_DEVICES = 10
# How long a push service keeps a message for a device that is offline.
JEEVES_PUSH_TTL_SECONDS = 60 * 60 * 12

# Error reporting (ADR 0039). Off without a DSN; the DSN lives only in /etc/jeeves/jeeves.env.
# Tracing is off by default: spans carry outgoing URLs (mailbox addresses, delta tokens).
SENTRY_DSN = env("SENTRY_DSN", default="")
SENTRY_ENVIRONMENT = env("SENTRY_ENVIRONMENT", default="production")
SENTRY_TRACES_SAMPLE_RATE = env.float("SENTRY_TRACES_SAMPLE_RATE", default=0.0)
init_sentry(
    SENTRY_DSN,
    environment=SENTRY_ENVIRONMENT,
    release=env("JEEVES_REVISION", default=""),
    traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    # httpx logs full URLs at INFO (mailbox addresses, delta tokens).
    "loggers": {"httpx": {"level": "WARNING"}, "httpcore": {"level": "WARNING"}},
}


# Skills accepted in the app from drafts written through MCP (ADR 0033). In the container this
# lives on the media volume so it survives deploys; repository skills stay in JEEVES_SKILLS_DIR.
JEEVES_LOCAL_SKILLS_DIR = env("JEEVES_LOCAL_SKILLS_DIR", default="")

# Jeeves as MCP server and OAuth 2.1 authorization server for Claude (ADR 0033).
JEEVES_BASE_URL = env("JEEVES_BASE_URL", default="http://localhost:8000").rstrip("/")
MCP_RESOURCE_URL = f"{JEEVES_BASE_URL}/mcp"
MCP_SCOPE = "jeeves"
# Redirect URIs that may register through Dynamic Client Registration (exact match).
MCP_ALLOWED_REDIRECT_URIS = env.list(
    "MCP_ALLOWED_REDIRECT_URIS",
    default=["https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"],
)
# Origins allowed to call /mcp from a browser (DNS rebinding protection).
MCP_ALLOWED_ORIGINS = env.list(
    "MCP_ALLOWED_ORIGINS", default=["https://claude.ai", "https://claude.com"]
)
OAUTH2_PROVIDER = {
    "SCOPES": {MCP_SCOPE: "Zugriff auf Jeeves über Claude"},
    "DEFAULT_SCOPES": [MCP_SCOPE],
    "OIDC_ISS_ENDPOINT": JEEVES_BASE_URL,
    "PKCE_REQUIRED": True,
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 30 * 24 * 3600,
    "ROTATE_REFRESH_TOKEN": True,
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    "REQUEST_APPROVAL_PROMPT": "auto",
    "ALLOWED_REDIRECT_URI_SCHEMES": ["https"],
    "DCR_ENABLED": True,
    "DCR_REGISTRATION_PERMISSION_CLASSES": ("jeeves.mcp_server.oauth.AllowedRedirectUris",),
    "OAUTH2_RESPONSE_TYPES_SUPPORTED": ["code"],
    "OAUTH2_GRANT_TYPES_SUPPORTED": ["authorization_code", "refresh_token"],
    "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": [
        "none",
        "client_secret_post",
        "client_secret_basic",
    ],
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    "COMPLIANT_BCP_RFC9700_ACCESS_TOKEN_TRANSPORT": True,
    "COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS": True,
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,
}
