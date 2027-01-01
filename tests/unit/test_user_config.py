"""Tests for the user's settings: layered config files, line-preserving writes, saved keys."""

from __future__ import annotations

import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest

import glowfin.config as config_module
from glowfin.config import Config, credentials_path, get_config, user_config_path
from glowfin.user_config import (
    SettingsError,
    key_status,
    locked_settings,
    save_api_key,
    set_toml_values,
    update_settings,
)


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A project config file that doesn't exist yet (and no stray env overrides)."""
    path = tmp_path / ".glowfin.toml"
    monkeypatch.setattr(config_module, "_TOML_CANDIDATES", (path,))
    for var in ("GLOWFIN_LLM_BACKEND", "GLOWFIN_LLM_MODEL", "GLOWFIN_LLM_BASE_URL", "GROQ_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env from the developer's checkout
    return path


def test_project_settings_override_user_settings_key_by_key(project: Path) -> None:
    user_config_path().parent.mkdir(parents=True, exist_ok=True)
    user_config_path().write_text(
        '[generation]\nllm_backend = "anthropic"\ndaily_token_budget = 5000\n', encoding="utf-8"
    )
    project.write_text('[generation]\nllm_model = "my-model"\n', encoding="utf-8")
    gen = Config().generation
    assert (gen.llm_backend, gen.llm_model, gen.daily_token_budget) == (
        "anthropic",
        "my-model",
        5000,
    )
    project.write_text("[generation]\ndaily_token_budget = 10\n", encoding="utf-8")
    assert Config().generation.daily_token_budget == 10


def test_set_values_keeps_comments_and_other_keys(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '# my settings\n[generation]\n# the model I like\nllm_model = "a"\n\n[ui]\neditor = "zed"\n',
        encoding="utf-8",
    )
    set_toml_values(path, "generation", {"llm_model": "b", "daily_token_budget": 100})
    set_toml_values(path, "drift", {"ci_mode": True})
    text = path.read_text(encoding="utf-8")
    assert "# my settings" in text and "# the model I like" in text
    assert 'llm_model = "b"' in text and "daily_token_budget = 100" in text
    assert text.index("daily_token_budget") < text.index("[ui]")  # stays in its section
    assert 'editor = "zed"' in text and "[drift]\nci_mode = true" in text
    set_toml_values(path, "generation", {"llm_model": None})
    assert "llm_model" not in path.read_text(encoding="utf-8")


def test_update_settings_validates_before_writing(project: Path) -> None:
    with pytest.raises(SettingsError):
        update_settings({"generation": {"llm_backend": "nonsense"}})
    with pytest.raises(SettingsError):
        update_settings({"generation": {"no_such_key": 1}})
    assert not user_config_path().exists()
    config = update_settings({"generation": {"llm_model": "x"}, "ui": {"editor": "cursor"}})
    assert (config.generation.llm_model, config.ui.editor) == ("x", "cursor")
    assert get_config().generation.llm_model == "x"


def test_saved_keys_are_private_and_never_shown(project: Path) -> None:
    save_api_key("GROQ_API_KEY", "gsk_secret")
    if sys.platform != "win32":  # Windows has no permission bits; the profile's ACL applies
        assert stat.S_IMODE(os.stat(credentials_path()).st_mode) == 0o600
    config = Config()
    assert config.groq_api_key is not None
    assert config.groq_api_key.get_secret_value() == "gsk_secret"
    status = key_status(config)
    assert status["groq"] == {"variable": "GROQ_API_KEY", "set": True, "source": "saved"}
    assert "gsk_secret" not in repr(status)

    save_api_key("GROQ_API_KEY", "gsk_other")
    assert credentials_path().read_text(encoding="utf-8").count("GROQ_API_KEY") == 1
    save_api_key("GROQ_API_KEY", None)
    assert Config().groq_api_key is None


@pytest.mark.parametrize("backend", ["groq", "anthropic", "openai"])
def test_empty_compose_key_keeps_saved_key(
    project: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    variable = f"{backend.upper()}_API_KEY"
    save_api_key(variable, "saved")
    monkeypatch.setenv(variable, "")

    config = Config()
    assert getattr(config, f"{backend}_api_key").get_secret_value() == "saved"
    assert key_status(config)[backend] == {"variable": variable, "set": True, "source": "saved"}


def test_empty_dotenv_key_keeps_saved_key(project: Path) -> None:
    save_api_key("GROQ_API_KEY", "saved")
    Path(".env").write_text("GROQ_API_KEY=\n", encoding="utf-8")
    assert key_status(Config())["groq"]["source"] == "saved"


def test_empty_environment_keeps_dotenv_urls(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Path(".env").write_text(
        "OLLAMA_BASE_URL=http://localhost:1234\nGLOWFIN_LLM_BASE_URL=http://localhost:5678\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    monkeypatch.setenv("GLOWFIN_LLM_BASE_URL", "")
    config = Config()
    assert config.ollama_base_url == "http://localhost:1234"
    assert config.generation.base_url == "http://localhost:5678"


def test_environment_wins_and_locks_the_setting(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_api_key("GROQ_API_KEY", "saved")
    monkeypatch.setenv("GROQ_API_KEY", "from-env")
    monkeypatch.setenv("GLOWFIN_LLM_MODEL", "env-model")
    config = Config()
    assert config.groq_api_key is not None
    assert config.groq_api_key.get_secret_value() == "from-env"
    assert key_status(config)["groq"]["source"] == "environment"
    assert "generation.llm_model" in locked_settings()
    project.write_text('[ui]\neditor = "zed"\n', encoding="utf-8")
    assert "ui.editor" in locked_settings()


def test_bad_key_input_is_refused(project: Path) -> None:
    with pytest.raises(SettingsError):
        save_api_key("GROQ_API_KEY", "a\nB=c")
    with pytest.raises(SettingsError):
        save_api_key("bad name", "x")


def test_set_values_preserves_trailing_comments_and_replaces_multiline_values(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "[generation]\n"
        'llm_model = "a"  # agreed with the team\n'
        'base_url = "http://example.test/#frag"  # keep this\n\n'
        "[index]\n"
        "languages = [\n"
        '  "python",  # old\n'
        '  "rust",\n'
        "]\n"
        'theme = "dark"\n',
        encoding="utf-8",
    )
    set_toml_values(
        path,
        "generation",
        {"llm_model": "b#c", "base_url": "http://new.test/#x"},
    )
    set_toml_values(path, "index", {"languages": ["python"]})
    text = path.read_text(encoding="utf-8")
    assert 'llm_model = "b#c"  # agreed with the team' in text
    assert 'base_url = "http://new.test/#x"  # keep this' in text
    assert 'languages = ["python"]' in text
    assert "old" not in text and 'theme = "dark"' in text
    assert tomllib.loads(text)["index"]["languages"] == ["python"]

    set_toml_values(path, "index", {"languages": None})
    text = path.read_text(encoding="utf-8")
    assert "languages" not in text and 'theme = "dark"' in text
    assert tomllib.loads(text)["index"] == {"theme": "dark"}


def test_dotenv_variable_locks_the_setting(project: Path) -> None:
    Path(".env").write_text("GLOWFIN_LLM_MODEL=from-dotenv\n", encoding="utf-8")
    locked = locked_settings()
    assert "GLOWFIN_LLM_MODEL" in locked["generation.llm_model"]
    assert ".env" in locked["generation.llm_model"]


def test_set_values_replaces_only_the_first_line_of_a_malformed_value(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[generation]\nllm_model = "abc\ntheme = "dark"\n',
        encoding="utf-8",
    )
    set_toml_values(path, "generation", {"llm_model": "fixed"})
    text = path.read_text(encoding="utf-8")
    assert 'llm_model = "fixed"' in text
    assert 'theme = "dark"' in text
    assert tomllib.loads(text)["generation"]["theme"] == "dark"

    path.write_text(
        '[index]\nlanguages = ["python"\ntheme = "dark"\n',
        encoding="utf-8",
    )
    set_toml_values(path, "index", {"languages": ["python"]})
    text = path.read_text(encoding="utf-8")
    assert 'languages = ["python"]' in text
    assert 'theme = "dark"' in text
    assert tomllib.loads(text)["index"]["theme"] == "dark"


def test_set_values_handles_a_valid_quoted_value_followed_by_another_key(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[generation]\nllm_model = """a""""\ntheme = "dark"\n',
        encoding="utf-8",
    )
    set_toml_values(path, "generation", {"llm_model": "b"})
    text = path.read_text(encoding="utf-8")
    assert 'llm_model = "b"' in text
    assert 'theme = "dark"' in text
    assert tomllib.loads(text)["generation"] == {"llm_model": "b", "theme": "dark"}
