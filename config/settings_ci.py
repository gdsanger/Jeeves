"""Settings selected explicitly for the disposable GitHub test database."""

from .settings import *  # noqa: F403

# The suite exercises login behavior with fixtures. Production keeps Django's configured hashers.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
