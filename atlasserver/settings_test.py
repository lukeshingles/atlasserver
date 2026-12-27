"""Settings for running the test suite.

Run with:
    DJANGO_SETTINGS_MODULE=atlasserver.settings_test ./manage.py test

The production settings hardcode MySQL, so without an override `manage.py test` fails on any
machine that has no MySQL server running. Tests default to an in-memory SQLite database here; CI
sets ATLASSERVER_TEST_DB=mysql so that the suite still runs against the engine used in production.
"""

import atexit
import os
import shutil
import tempfile
import typing as t
from pathlib import Path

# Set before the star import, because settings.py applies its production hardening under a plain
# `if not DEBUG:` at import time — assigning DEBUG afterwards would be too late. A plain
# assignment, not setdefault: an operator's exported ATLASSERVER_DEBUG=0 (or one in .env, which
# load_dotenv applies with override=True during the import below) must not put the test suite
# into hardened mode.
os.environ["ATLASSERVER_DEBUG"] = "1"

# a real key is not needed to run the tests, but settings.py refuses to import without one, and
# this module must import everywhere: mypy's django-stubs plugin loads it, including on machines
# and CI jobs that have no .env or secrets. setdefault, not assignment, so a real key from the
# environment (or from .env, which load_dotenv applies with override=True) still wins.
os.environ.setdefault("ATLASSERVER_DJANGO_SECRET_KEY", "test-secret-key-not-for-production")

from atlasserver.settings import *  # noqa: F403
from atlasserver.settings import CACHES as _PRODUCTION_CACHES
from atlasserver.settings import LOGGING as _PRODUCTION_LOGGING

DEBUG = True

# A second guard for the same settings: the env var above can still lose to BASE_DIR/.env
# (load_dotenv overrides the environment), and these four break the suite outright when they leak
# in — SECURE_SSL_REDIRECT answers every test-client request with a 301, and the plain-http test
# client never sends secure-only cookies back.
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_HSTS_SECONDS = 0

# A developer's .env may set ATLASSERVER_SITE_NOTICE (load_dotenv overrides the environment).
# Tests that need a note supply one with override_settings; every other test renders with none.
SITE_NOTICE = ""

if os.environ.get("ATLASSERVER_TEST_DB", "sqlite").lower() != "mysql":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    }

# the file-based caches are shared between runs (and with the dev server), so a stale entry from an
# earlier run whose task happened to receive the same id would leak into a test. Use locmem, which
# starts empty in every process.
# the aliases are taken from the real settings rather than listed again: a second list is one that
# can be forgotten, and an alias missing from it fails as "cache not configured" only once some
# test happens to touch it.
# OPTIONS and TIMEOUT are carried over as well, so that the test caches run under the same contract
# as production.
CACHES = {
    name: {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": name,
        **{key: value for key, value in config.items() if key in ("OPTIONS", "TIMEOUT")},
    }
    for name, config in _PRODUCTION_CACHES.items()
}

# The files of this run. Each run has its own directory, and thus a lock of an earlier run cannot
# refuse a render here.
_TEST_FILES_DIR = Path(tempfile.mkdtemp(prefix="atlasserver-test-"))
atexit.register(shutil.rmtree, _TEST_FILES_DIR, ignore_errors=True)

LOCKS_DIR = _TEST_FILES_DIR / "locks"
LOCKS_DIR.mkdir()

# The task ids of the test database start at 1. A test that deletes a task also deletes the result
# files with its id. Thus the tests must not use the directories of the checkout. A test that needs
# a file of the repository gets its path from BASE_DIR.
STATIC_ROOT = _TEST_FILES_DIR / "static"
RESULTS_DIR = STATIC_ROOT / "results"
RESULTS_DIR.mkdir(parents=True)
TASK_INPUTS_DIR = _TEST_FILES_DIR / "taskinputs"

# many tests cause a server error on purpose, and the log of the developer must not show these errors
_LOG_HANDLERS = t.cast("dict[str, dict[str, t.Any]]", _PRODUCTION_LOGGING["handlers"])
LOGGING = {
    **_PRODUCTION_LOGGING,
    "handlers": {
        **_LOG_HANDLERS,
        "file": {**_LOG_HANDLERS["file"], "filename": _TEST_FILES_DIR / "djangodebug.log"},
    },
}

# MAILERS is deliberately not overridden here: Django's test runner already swaps every mailer's
# backend for locmem, so result emails land in django.core.mail.outbox rather than being sent.

# password hashing dominates the runtime of tests that create users
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
