# ADR 0020: Django 6.1

- Status: Accepted
- Date: 2026-12-12

## Context

K0 started on Django 5.2 LTS. Django 6.1 is the current release; the project is new and has no installed base to protect.

## Decision

Jeeves runs on Django 6.1. django-q2, pgvector and django-environ work with it; django-storages does not list 6.x yet and is checked once S3 is used for real.

## Consequences

Upgrades follow the Django release cycle (non-LTS until the next LTS).
