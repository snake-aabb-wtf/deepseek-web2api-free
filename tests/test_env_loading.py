"""Project .env loading, precedence, and startup validation for every launch path."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"

_DROP_FOR_DEFAULTS = (
    "HOST",
    "PORT",
    "MODEL_NAME",
    "DEEPSEEK_PROMPT_CHAR_LIMIT",
    "DSML_MAX_BUFFER_BYTES",
    "REQUEST_LOG_CONTENT",
    "REQUEST_LOG_DETAIL",
    "REQUEST_LOG_MAX_LINES",
    "LOG_LEVEL",
    "LOG_FORMAT",
    "DEEPSEEK_ADMIN_PASSWORD",
    "SESSION_CACHE_TTL",
    "THINKING",
    "SEARCH",
    "MODE",
)


@pytest.fixture
def isolated_dotenv():
    """Replace the project .env for one test, then restore the original file."""
    backup = ENV_PATH.read_bytes() if ENV_PATH.exists() else None
    try:
        yield ENV_PATH
    finally:
        if backup is None:
            if ENV_PATH.exists():
                ENV_PATH.unlink()
        else:
            ENV_PATH.write_bytes(backup)


def _run(code: str, *, extra_env: dict[str, str] | None = None, drop: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in drop:
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    env.setdefault("ACCOUNT_STORE_PATH", str(PROJECT_ROOT / "data" / "accounts.ci.json"))
    env.setdefault(
        "API_KEY_STORE_PATH",
        str(Path(tempfile.gettempdir()) / f"ds2api-envtest-{os.getpid()}.sqlite3"),
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _write_env(path: Path, values: dict[str, str]) -> None:
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")


def _payload_lines(stdout: str) -> list[str]:
    """Drop structured server logs so assertions can read printed values."""
    lines = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("{") and '"logger"' in stripped:
            continue
        lines.append(line)
    return lines


def test_server_reads_host_port_from_dotenv(isolated_dotenv):
    _write_env(isolated_dotenv, {"HOST": "127.0.0.1", "PORT": "18081", "MODEL_NAME": "from-dotenv"})
    result = _run(
        "import server; print(server.HOST); print(server.PORT); print(server.MODEL_NAME)",
        drop=("HOST", "PORT", "MODEL_NAME"),
    )
    assert result.returncode == 0, result.stderr
    assert _payload_lines(result.stdout)[:3] == ["127.0.0.1", "18081", "from-dotenv"]


def test_os_env_overrides_dotenv(isolated_dotenv):
    _write_env(isolated_dotenv, {"HOST": "127.0.0.1", "PORT": "18081", "MODEL_NAME": "from-dotenv"})
    result = _run(
        "import server; print(server.HOST); print(server.PORT); print(server.MODEL_NAME)",
        extra_env={"HOST": "127.0.0.2", "PORT": "19091", "MODEL_NAME": "from-os"},
    )
    assert result.returncode == 0, result.stderr
    assert _payload_lines(result.stdout)[:3] == ["127.0.0.2", "19091", "from-os"]


def test_defaults_when_dotenv_and_os_are_absent(isolated_dotenv):
    if isolated_dotenv.exists():
        isolated_dotenv.unlink()
    result = _run(
        "import server; print(server.HOST); print(server.PORT); print(server.MODEL_NAME)",
        drop=("HOST", "PORT", "MODEL_NAME"),
    )
    assert result.returncode == 0, result.stderr
    assert _payload_lines(result.stdout)[:3] == ["127.0.0.1", "8080", "deepseek-chat"]


def test_standalone_imports_honor_dotenv(isolated_dotenv):
    _write_env(
        isolated_dotenv,
        {
            "DEEPSEEK_PROMPT_CHAR_LIMIT": "12345",
            "DSML_MAX_BUFFER_BYTES": "2048",
            "REQUEST_LOG_CONTENT": "1",
            "REQUEST_LOG_MAX_LINES": "42",
            "LOG_LEVEL": "ERROR",
            "DEEPSEEK_ADMIN_PASSWORD": "from-dotenv-admin",
            "SESSION_CACHE_TTL": "1234",
        },
    )
    result = _run(
        "\n".join(
            [
                "import prompt_compressor, tool_sieve, request_log, logger, admin, session_cache",
                "print(prompt_compressor.DEFAULT_LIMIT)",
                "print(tool_sieve.MAX_CAPTURE_BUFFER)",
                "print(int(request_log.RECORD_CONTENT))",
                "print(request_log.MAX_FILE_LINES)",
                "print(logger._LOG_LEVEL)",
                "print(admin._ADMIN_PASSWORD)",
                "print(session_cache.SESSION_CACHE_TTL)",
            ]
        ),
        drop=_DROP_FOR_DEFAULTS,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:7] == [
        "12345",
        "2048",
        "1",
        "42",
        "ERROR",
        "from-dotenv-admin",
        "1234",
    ]


def test_standalone_os_env_overrides_dotenv(isolated_dotenv):
    _write_env(
        isolated_dotenv,
        {
            "DEEPSEEK_PROMPT_CHAR_LIMIT": "12345",
            "DSML_MAX_BUFFER_BYTES": "2048",
        },
    )
    result = _run(
        "import prompt_compressor, tool_sieve; print(prompt_compressor.DEFAULT_LIMIT); print(tool_sieve.MAX_CAPTURE_BUFFER)",
        extra_env={"DEEPSEEK_PROMPT_CHAR_LIMIT": "33333", "DSML_MAX_BUFFER_BYTES": "4096"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:2] == ["33333", "4096"]


def test_importing_server_honors_dotenv_for_dependent_modules(isolated_dotenv):
    _write_env(
        isolated_dotenv,
        {
            "DEEPSEEK_PROMPT_CHAR_LIMIT": "11111",
            "DSML_MAX_BUFFER_BYTES": "3072",
            "DEEPSEEK_ADMIN_PASSWORD": "server-dotenv-admin",
            "LOG_LEVEL": "ERROR",
        },
    )
    result = _run(
        "\n".join(
            [
                "import server, prompt_compressor, tool_sieve, admin, logger",
                "print(prompt_compressor.DEFAULT_LIMIT)",
                "print(tool_sieve.MAX_CAPTURE_BUFFER)",
                "print(admin._ADMIN_PASSWORD)",
                "print(logger._LOG_LEVEL)",
            ]
        ),
        drop=_DROP_FOR_DEFAULTS,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:4] == [
        "11111",
        "3072",
        "server-dotenv-admin",
        "ERROR",
    ]


def test_lifespan_runs_startup_validation_and_is_deduplicated(isolated_dotenv):
    if isolated_dotenv.exists():
        isolated_dotenv.unlink()
    result = _run(
        "\n".join(
            [
                "import server",
                "from fastapi.testclient import TestClient",
                "with TestClient(server.app) as client:",
                "    r = client.get('/health')",
                "    assert r.status_code == 200, r.text",
                "server._validate_startup()",
                "print('lifespan-ok')",
            ]
        ),
        extra_env={
            "HOST": "127.0.0.1",
            "PORT": "18082",
            "DEEPSEEK_ADMIN_PASSWORD": "ci-env-loading-pw",
            "ALLOW_INSECURE_PUBLIC_DEFAULTS": "false",
        },
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "lifespan-ok" in result.stdout


def test_lifespan_refuses_public_bind_with_weak_password(isolated_dotenv):
    if isolated_dotenv.exists():
        isolated_dotenv.unlink()
    result = _run(
        "\n".join(
            [
                "import server",
                "from fastapi.testclient import TestClient",
                "with TestClient(server.app) as client:",
                "    client.get('/health')",
                "raise SystemExit('FAIL: expected refusal')",
            ]
        ),
        extra_env={
            "HOST": "0.0.0.0",
            "DEEPSEEK_ADMIN_PASSWORD": "admin",
            "ALLOW_INSECURE_PUBLIC_DEFAULTS": "false",
        },
    )
    combined = result.stderr + result.stdout
    assert result.returncode != 0, combined
    assert "Refusing to start with default admin password on a public bind" in combined
    assert "SystemExit: 2" in combined


def test_python_server_refusal_banner_is_printed_once(isolated_dotenv):
    if isolated_dotenv.exists():
        isolated_dotenv.unlink()
    env = os.environ.copy()
    env.update(
        {
            "HOST": "0.0.0.0",
            "DEEPSEEK_ADMIN_PASSWORD": "admin",
            "ALLOW_INSECURE_PUBLIC_DEFAULTS": "false",
            "ACCOUNT_STORE_PATH": str(PROJECT_ROOT / "data" / "accounts.ci.json"),
            "API_KEY_STORE_PATH": str(
                Path(tempfile.gettempdir()) / f"ds2api-envtest-{os.getpid()}.sqlite3"
            ),
        }
    )
    result = subprocess.run(
        [sys.executable, "server.py"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    combined = result.stderr + result.stdout
    assert result.returncode == 2, combined
    assert combined.count("FATAL: Refusing to start with default admin password on a public bind.") == 1
    assert ("=" * 72) in combined
    assert "\n=\n=\n=" not in combined
