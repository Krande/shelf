"""Which database `scripts/check_old_code.py` works in: it drops it first."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_old_code.py"
_spec = importlib.util.spec_from_file_location("check_old_code", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_old_code = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_old_code)

FROM_FILE = "postgresql+asyncpg://file@db.example:5433/shelf?ssl=disable"
FROM_ENV = "postgresql+asyncpg://env@other.example/shelf"


@pytest.mark.parametrize("cwd", ["root", "backend", "elsewhere"])
@pytest.mark.parametrize("env", [None, FROM_ENV])
def test_the_url_comes_from_the_environment_or_backend_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str, env: str | None
) -> None:
    """Wherever it is started, for the database it recreates and for both
    processes it starts."""
    for name in ("backend", "elsewhere"):
        (tmp_path / name).mkdir()
    (tmp_path / "backend" / ".env").write_text(f"SHELF_DATABASE_URL={FROM_FILE}\n")
    monkeypatch.chdir(tmp_path if cwd == "root" else tmp_path / cwd)
    monkeypatch.setattr(check_old_code, "BACKEND", tmp_path / "backend")
    if env is None:
        monkeypatch.delenv("SHELF_DATABASE_URL")
    else:
        monkeypatch.setenv("SHELF_DATABASE_URL", env)

    used: list[str] = []

    async def recreate(url: str) -> None:
        used.append(url)

    def run(_args: list[str], *, env: dict[str, str], **_kwargs: Any) -> Any:
        used.append(env["SHELF_DATABASE_URL"])
        return subprocess.CompletedProcess(_args, 0)

    empty_tar = subprocess.CompletedProcess([], 0, stdout=b"\0" * 10240)
    monkeypatch.setattr(check_old_code, "_git", lambda *_args: empty_tar)
    monkeypatch.setattr(check_old_code, "_recreate_database", recreate)
    monkeypatch.setattr(check_old_code.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["check_old_code.py", "--old", "v1.0.0"])

    assert check_old_code.main() == 0

    expected = (env or FROM_FILE).replace("/shelf", "/shelf_oldcode")
    assert used == [expected] * 3


@pytest.mark.parametrize("query", ["", "?ssl=disable"])
def test_only_the_database_name_changes(query: str) -> None:
    url = f"postgresql+asyncpg://user:p%40ss@db.example:5433/shelf{query}"
    own = check_old_code.own_database(url)
    assert own == url.replace("/shelf", "/shelf_oldcode")
    assert check_old_code.with_database(own, "postgres") == url.replace("/shelf", "/postgres")


def test_a_name_that_postgres_cuts_down_to_the_configured_one_is_refused() -> None:
    with pytest.raises(SystemExit, match="too long"):
        check_old_code.own_database(f"postgresql+asyncpg://db.example/{'x' * 63}")
