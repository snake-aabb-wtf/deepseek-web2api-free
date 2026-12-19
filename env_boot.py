"""Load the project-root ``.env`` before import-time configuration reads.

``python-dotenv`` does not override variables that already exist in the
process environment, so the precedence is always:

    OS environment  >  .env  >  code defaults

The path is anchored to this file's directory so launching from another
working directory still finds the project's ``.env``.
"""
from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent
ENV_PATH = PROJECT_ROOT / ".env"

_startup_checked = False


def load_project_env() -> bool:
    """Load ``<repo>/.env`` without overriding existing OS environment values."""
    return load_dotenv(ENV_PATH)


def claim_startup_check() -> bool:
    """Return True the first time this process should run startup validation.

    ``python server.py`` validates in ``__main__`` and Uvicorn then imports
    ``server:app`` as a second module object. A process-wide latch keeps the
    FastAPI lifespan hook from running the same checks twice.
    """
    global _startup_checked
    if _startup_checked:
        return False
    _startup_checked = True
    return True
