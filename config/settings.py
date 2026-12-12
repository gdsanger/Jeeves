"""Django settings for Jeeves.

All environment-dependent values come from the environment (or a local ``.env``).
"""

from pathlib import Path

import environ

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
    "django_q",
    *JEEVES_APPS,
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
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
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
else:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": BASE_DIR / "media"},
        },
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }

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

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
