# Jeeves application image: web (Gunicorn + Uvicorn workers, ASGI) and django-q2 worker.
# Built on the Linux box by deploy/deploy.sh; see docs/deployment.md and ADR 0029.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# gettext: compilemessages (the .mo files are not in the repository).
RUN apt-get update \
    && apt-get install -y --no-install-recommends gettext \
    && rm -rf /var/lib/apt/lists/*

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
