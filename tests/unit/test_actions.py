"""Tests for the GitHub Actions in this repository: they run in repositories we don't control."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("action", ["action.yml", "bot/action.yml"])
def test_python_never_imports_from_the_checked_out_repository(action: str) -> None:
    text = (ROOT / action).read_text(encoding="utf-8")
    calls = re.findall(r'(?:"\$GLOWFIN_PYTHON"|\bpython3?) -.*', text)
    assert calls
    assert [c for c in calls if not c.startswith('"$GLOWFIN_PYTHON" -P ')] == []


@pytest.mark.parametrize(
    "args", [["-m", "glowfin.drift.github", "--help"], ["-c", "import json"], ["-"]]
)
def test_the_flag_keeps_the_repositorys_files_out(tmp_path: Path, args: list[str]) -> None:
    (tmp_path / "json.py").write_text("raise SystemExit('repository code ran')\n")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}

    def run(*flags: str) -> str:
        command = [sys.executable, *flags, *args]
        done = subprocess.run(
            command, cwd=tmp_path, env=env, input="import json\n", capture_output=True, text=True
        )
        return done.stderr

    assert "repository code ran" in run()
    assert "repository code ran" not in run("-P")
