# Jeeves application image: web (Gunicorn + Uvicorn workers, ASGI) and django-q2 worker.
# Built on the Linux box by deploy/deploy.sh; see docs/deployment.md and ADR 0031.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# gettext: compilemessages (the .mo files are not in the repository).
# age + postgresql-client: database backup and restore test in the worker (ADR 0044).
# git: shallow clone for the read-only code research (ADR 0057); the Claude Code CLI itself
# comes bundled with the claude-agent-sdk wheel.
# The client comes from the PostgreSQL apt repository so that its major version matches the
# server (pgvector/pgvector:pg16 in deploy/compose.yaml); Debian ships only its own major.
ARG PG_MAJOR=16
RUN apt-get update \
    && apt-get install -y --no-install-recommends gettext age ca-certificates curl git \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
        https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-${PG_MAJOR} \
    && apt-get purge -y curl && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* \
    && pg_dump --version | grep -q " ${PG_MAJOR}\." \
    && age --version

RUN useradd --system --create-home --home-dir /home/jeeves --uid 10001 jeeves

WORKDIR /app

# Dependencies first so that code changes reuse the cached layer.
COPY pyproject.toml ./
RUN pip install --upgrade pip \
    && python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; print('\n'.join(p['dependencies'] + p['optional-dependencies']['prod']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY . .

# Build-time steps need no database and no secrets.
ENV JEEVES_STATICFILES_BACKEND=whitenoise.storage.CompressedManifestStaticFilesStorage
RUN DJANGO_SECRET_KEY=build-only python manage.py collectstatic --noinput \
    && DJANGO_SECRET_KEY=build-only python manage.py compilemessages \
    && python manage.py lint_skills \
    && python manage.py lint_agents \
    && mkdir -p /app/media \
    && chown -R jeeves:jeeves /app

ARG JEEVES_REVISION=unknown
ENV JEEVES_REVISION=${JEEVES_REVISION}

USER jeeves
EXPOSE 8000

CMD ["gunicorn", "config.asgi:application", \
     "--worker-class", "uvicorn_worker.UvicornWorker", \
     "--bind", "0.0.0.0:8000", "--workers", "3", "--timeout", "60", \
     "--access-logfile", "-"]
