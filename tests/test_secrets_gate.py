"""scripts/ci_gate_secrets.sh: секрет в добавленных строках виден в файле любого размера."""

# ruff: noqa: S603, S607
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "scripts" / "ci_gate_secrets.sh"
TOKEN = "sk" + "-" + "a1B2" * 9
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (f"key = {TOKEN}\n", 1),
        (f"key = {TOKEN}\n" + "line\n" * 40_000, 1),
        ("line\n" * 40_000, 0),
    ],
    ids=["small", "first_line_of_a_large_file", "clean"],
)
def test_secret_scan(tmp_path: Path, text: str, code: int) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    (tmp_path / "a.txt").write_text(text)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "change")
    shutil.copy(GATE, tmp_path / "gate.sh")
    done = subprocess.run(
        ["bash", "gate.sh", "HEAD~1", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == code, done.stdout + done.stderr
    assert TOKEN not in done.stdout
