"""Tests for the example config check in scripts/gen_docs.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from glowfin.config import IndexConfig

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def gen_docs() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "gen_docs", ROOT / "scripts" / "gen_docs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_example(path: Path, languages: list[str]) -> Path:
    listed = ", ".join(f'"{language}"' for language in languages)
    path.write_text(f"[index]\nlanguages = [{listed}]\n", encoding="utf-8")
    return path


def test_example_lists_default_languages(gen_docs: ModuleType) -> None:
    assert gen_docs.check_example() == []


def test_example_missing_language_is_named(
    gen_docs: ModuleType, tmp_path: Path
) -> None:
    languages = [
        language for language in IndexConfig().languages if language != "rust"
    ]
    example = _write_example(tmp_path / ".glowfin.toml.example", languages)
    problems = gen_docs.check_example(example)
    assert any("rust" in problem for problem in problems)


def test_example_extra_language_is_named(
    gen_docs: ModuleType, tmp_path: Path
) -> None:
    languages = [*IndexConfig().languages, "haskell"]
    example = _write_example(tmp_path / ".glowfin.toml.example", languages)
    problems = gen_docs.check_example(example)
    assert any("haskell" in problem for problem in problems)
