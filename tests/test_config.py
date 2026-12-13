"""Server settings sources: the example env files and Alembic's database URL."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from valt.server.config import Settings

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_ONLY_KEYS = {"DB_PASSWORD", "HOST_BIND"}


def _keys(path: Path) -> set[str]:
    lines = path.read_text().splitlines()
    return {line.split("=", 1)[0] for line in lines if line and not line.startswith("#")}


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop server settings from the environment so only the .env file counts."""
    for key in Settings.model_fields:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("clean_env")
def test_source_example_loads_and_lists_every_setting() -> None:
    path = ROOT / ".env.source.example"
    assert _keys(path) == set(Settings.model_fields)
    settings = Settings(_env_file=path)  # type: ignore[call-arg]
    assert settings.DATABASE_URL.startswith("postgresql+asyncpg://")


@pytest.mark.usefixtures("clean_env")
def test_compose_example_is_refused_outside_compose(tmp_path: Path) -> None:
    example = ROOT / ".env.example"
    assert _keys(example) - set(Settings.model_fields) == COMPOSE_ONLY_KEYS
    # As an operator fills it in; an empty extra value is not reported.
    path = tmp_path / ".env"
    path.write_text(example.read_text().replace("DB_PASSWORD=\n", "DB_PASSWORD=example\n"))
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=path)  # type: ignore[call-arg]
    assert {str(error["loc"][0]).upper() for error in exc.value.errors()} == COMPOSE_ONLY_KEYS
    assert {error["type"] for error in exc.value.errors()} == {"extra_forbidden"}


def _alembic_current(cwd: Path, env_url: str | None) -> str:
    env = {k: v for k, v in os.environ.items() if k not in Settings.model_fields}
    if env_url is not None:
        env["DATABASE_URL"] = env_url
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "current"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0
    return proc.stdout + proc.stderr


# An unknown driver name fails before any connection, and the error names it,
# which shows which URL Alembic picked.
DOTENV_URL = "postgresql+fromdotenv://valt:valt@localhost:5432/valt"
ENVIRON_URL = "postgresql+fromenviron://valt:valt@localhost:5432/valt"


def test_alembic_reads_database_url_from_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"DATABASE_URL={DOTENV_URL}\n")
    output = _alembic_current(tmp_path, env_url=None)
    assert "postgresql.fromdotenv" in output


def test_alembic_environment_overrides_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"DATABASE_URL={DOTENV_URL}\n")
    output = _alembic_current(tmp_path, env_url=ENVIRON_URL)
    assert "postgresql.fromenviron" in output


def test_alembic_refuses_unknown_dotenv_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"DATABASE_URL={DOTENV_URL}\nHOST_BIND=127.0.0.1\n")
    output = _alembic_current(tmp_path, env_url=None)
    assert "host_bind" in output
    assert "Extra inputs are not permitted" in output
