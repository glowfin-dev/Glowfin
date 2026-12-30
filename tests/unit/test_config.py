"""Config resolution, including the names used before RepoLens was renamed to Glowfin."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
from pydantic import SecretStr

from glowfin import config as config_module
from glowfin.config import Config, refused_token


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run each test in an empty HOME and working dir with no Glowfin/RepoLens variables."""
    for name in (
        "GLOWFIN_DATA_DIR",
        "REPOLENS_DATA_DIR",
        "GLOWFIN_LOG_LEVEL",
        "REPOLENS_LOG_LEVEL",
        "GLOWFIN_API_TOKEN",
        "GLOWFIN_LLM_API_KEY",
        "DATA_DIR",
        "LOG_LEVEL",
        "API_TOKEN",
        "LLM_API_KEY",
        "SERVER",
        "UI",
        "LINKS",
        "INDEX",
        "RETRIEVAL",
        "GENERATION",
        "DRIFT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))  # the home folder on Windows
    (tmp_path / "home").mkdir()
    monkeypatch.chdir(tmp_path)


def test_default_data_dir_is_glowfin(tmp_path: Path) -> None:
    assert Config().data_dir == tmp_path / "home" / ".glowfin"


def _with_indexes(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "metadata.db").write_bytes(b"")
    return folder


def test_pre_rename_data_dir_is_kept_when_it_is_the_only_one(tmp_path: Path) -> None:
    legacy = _with_indexes(tmp_path / "home" / ".repolens")
    assert Config().data_dir == legacy


def test_saving_a_setting_does_not_switch_to_an_empty_data_dir(tmp_path: Path) -> None:
    legacy = _with_indexes(tmp_path / "home" / ".repolens")
    (tmp_path / "home" / ".glowfin").mkdir()
    (tmp_path / "home" / ".glowfin" / "config.toml").write_text('[ui]\neditor = "zed"\n')
    assert Config().data_dir == legacy


def test_new_data_dir_wins_once_it_holds_indexes(tmp_path: Path) -> None:
    _with_indexes(tmp_path / "home" / ".repolens")
    current = _with_indexes(tmp_path / "home" / ".glowfin")
    assert Config().data_dir == current


def test_a_folder_named_like_the_database_is_not_an_index(tmp_path: Path) -> None:
    (tmp_path / "home" / ".repolens" / "metadata.db").mkdir(parents=True)
    assert Config().data_dir == tmp_path / "home" / ".glowfin"


def test_env_vars_new_and_old_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("REPOLENS_DATA_DIR", str(tmp_path / "old"))
    monkeypatch.setenv("REPOLENS_LOG_LEVEL", "debug")
    cfg = Config()
    assert cfg.data_dir == tmp_path / "old"
    assert cfg.log_level == "DEBUG"

    monkeypatch.setenv("GLOWFIN_DATA_DIR", str(tmp_path / "new"))
    assert Config().data_dir == tmp_path / "new"


def test_toml_lookup_prefers_new_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    candidates = (tmp_path / ".glowfin.toml", tmp_path / ".repolens.toml")
    monkeypatch.setattr(config_module, "_TOML_CANDIDATES", candidates)

    candidates[1].write_text("[retrieval]\ntop_k_rerank = 5\n", encoding="utf-8")
    assert Config().retrieval.top_k_rerank == 5

    candidates[0].write_text("[retrieval]\ntop_k_rerank = 6\n", encoding="utf-8")
    assert Config().retrieval.top_k_rerank == 6


def test_settings_from_older_versions_are_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    candidates = (tmp_path / ".glowfin.toml",)
    monkeypatch.setattr(config_module, "_TOML_CANDIDATES", candidates)
    candidates[0].write_text(
        '[drift]\nseverity_threshold = "high"\nmax_llm_statements = 10\n', encoding="utf-8"
    )
    assert Config().drift.max_llm_statements == 10


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("SERVER", "production"),
        ("UI", "gtk"),
        ("LINKS", "yes"),
        ("INDEX", "1"),
        ("RETRIEVAL", "dense"),
        ("GENERATION", "fast"),
        ("DRIFT", "off"),
    ],
)
def test_section_env_vars_from_other_programs_are_ignored(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    monkeypatch.setenv(var, value)
    cfg = Config()
    assert cfg.server.allowed_hosts == []
    assert cfg.ui.editor == "vscode"
    assert cfg.links.forge is None
    assert cfg.index.include_docs is True

    monkeypatch.delenv(var)
    Path(".env").write_text(f"{var}={value}\n", encoding="utf-8")
    cfg = Config()
    assert cfg.server.allowed_hosts == []
    assert cfg.ui.editor == "vscode"
    assert cfg.links.forge is None
    assert cfg.index.include_docs is True


def test_unprefixed_data_dir_in_env_and_dotenv_is_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected = tmp_path / "home" / ".glowfin"
    Path(".env").write_text("DATA_DIR=./data\n", encoding="utf-8")
    assert Config().data_dir == expected

    monkeypatch.setenv("DATA_DIR", "./data")
    assert Config().data_dir == expected


def test_unprefixed_log_level_in_env_and_dotenv_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Path(".env").write_text("LOG_LEVEL=debug\n", encoding="utf-8")
    assert Config().log_level == "INFO"

    monkeypatch.setenv("LOG_LEVEL", "debug")
    assert Config().log_level == "INFO"


def test_unprefixed_api_token_and_llm_api_key_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("API_TOKEN", "other-app-token")
    monkeypatch.setenv("LLM_API_KEY", "other-app-key")
    cfg = Config()
    assert cfg.api_token is None
    assert cfg.llm_api_key is None
    assert refused_token(cfg) is None

    monkeypatch.delenv("API_TOKEN")
    monkeypatch.delenv("LLM_API_KEY")
    Path(".env").write_text(
        "API_TOKEN=other-app-token\nLLM_API_KEY=other-app-key\n", encoding="utf-8"
    )
    cfg = Config()
    assert cfg.api_token is None
    assert cfg.llm_api_key is None
    assert refused_token(cfg) is None


def test_short_field_names_still_work_in_toml_and_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    Path(".glowfin.toml").write_text(
        f'data_dir = "{(tmp_path / "from-toml").as_posix()}"\n'
        'log_level = "warning"\n'
        '[ui]\neditor = "zed"\n',
        encoding="utf-8",
    )
    cfg = Config()
    assert cfg.data_dir == tmp_path / "from-toml"
    assert cfg.log_level == "WARNING"
    assert cfg.ui.editor == "zed"

    monkeypatch.setenv("GLOWFIN_DATA_DIR", str(tmp_path / "from-env"))
    assert Config().data_dir == tmp_path / "from-env"

    explicit = Config(
        data_dir=tmp_path / "from-code",
        log_level="error",
        api_token=SecretStr("code-token"),
    )  # type: ignore[call-arg]
    assert explicit.data_dir == tmp_path / "from-code"
    assert explicit.log_level == "ERROR"
    assert explicit.api_token is not None
    assert explicit.api_token.get_secret_value() == "code-token"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes require os.mkfifo")
def test_dotenv_named_pipe_reads_api_keys(tmp_path: Path) -> None:
    """A named-pipe .env (such as from 1Password) is read by _dotenv_values."""
    pipe = tmp_path / ".env"
    os.mkfifo(pipe)  # type: ignore[attr-defined]

    def _writer() -> None:
        pipe.write_text("GROQ_API_KEY=from-fifo\n", encoding="utf-8")

    thread = threading.Thread(target=_writer)
    thread.start()
    try:
        cfg = Config()
    finally:
        thread.join(timeout=5)
    assert cfg.groq_api_key is not None
    assert cfg.groq_api_key.get_secret_value() == "from-fifo"
