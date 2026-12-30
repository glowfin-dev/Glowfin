"""Ambiguous repository targets in ``glowfin index`` and MCP ``index_repository`` (#261)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from rich.console import Console

from glowfin.cli import _common, repos as cli_repos
from glowfin.mcp.protocol import ToolError
from glowfin.mcp.tools import Engine, Tools
from glowfin.storage import lookup
from glowfin.storage.metadata import RepoRecord


def _repo(repo_id: str, name: str, source: Path) -> RepoRecord:
    return RepoRecord(id=repo_id, name=name, source=str(source), updated_at="2026-12-30")


class _FakeMetadata:
    def __init__(self, records: list[RepoRecord]) -> None:
        self._records = records

    def list_repos(self) -> list[RepoRecord]:
        return list(self._records)


@pytest.mark.parametrize(
    "target",
    [
        "https://github.com/ann/api",
        "ann/api",
        "api",
    ],
)
def test_index_target_prints_matching_ids_when_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    first = tmp_path / "copy1" / "api"
    second = tmp_path / "copy2" / "api"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    records = [
        _repo("1111aaaa-0000-0000-0000-000000000000", "api", first),
        _repo("2222bbbb-0000-0000-0000-000000000000", "api", second),
    ]
    state = SimpleNamespace(metadata=_FakeMetadata(records), data_dir=tmp_path / "data")
    monkeypatch.setattr(lookup, "_repo_web_key", lambda _repo: "github.com/ann/api")
    monkeypatch.chdir(tmp_path)

    captured = Console(record=True, width=200)
    monkeypatch.setattr(_common, "err", captured)

    with pytest.raises(typer.Exit) as raised:
        cli_repos.index_target(state, target, out=Console(record=True))

    assert raised.value.exit_code == 2
    output = captured.export_text()
    assert "Name one by its id:" in output
    assert "1111aaaa" in output
    assert "2222bbbb" in output


@pytest.mark.parametrize(
    "target",
    [
        "https://github.com/ann/api",
        "ann/api",
        "api",
    ],
)
def test_mcp_index_repository_includes_matching_ids_when_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    first = tmp_path / "copy1" / "api"
    second = tmp_path / "copy2" / "api"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    records = [
        _repo("1111aaaa-0000-0000-0000-000000000000", "api", first),
        _repo("2222bbbb-0000-0000-0000-000000000000", "api", second),
    ]
    state = SimpleNamespace(metadata=_FakeMetadata(records), data_dir=tmp_path / "data")
    monkeypatch.setattr(lookup, "_repo_web_key", lambda _repo: "github.com/ann/api")

    tools = Tools(Engine(None, tmp_path))
    with pytest.raises(ToolError) as raised:
        tools._source(state, target)

    message = str(raised.value)
    assert "matches 2 repositories" in message
    assert "Name one by its id:" in message
    assert "1111aaaa" in message
    assert "2222bbbb" in message
