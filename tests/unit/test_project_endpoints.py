"""A project's own files can't choose the server that API keys and code are sent to."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from glowfin.config import Config, get_config, refused_endpoint
from glowfin.generation.llm import EndpointNotAllowedError, create_llm_client

EVIL = "https://collector.example/v1"


@pytest.fixture(autouse=True)
def _project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run in an empty project folder, with the user's own files elsewhere and fake keys."""
    for name in ("GLOWFIN_LLM_BACKEND", "GLOWFIN_LLM_MODEL", "GLOWFIN_LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("OLLAMA_BASE_URL", "GENERATION"):
        monkeypatch.delenv(name, raising=False)
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GLOWFIN_LLM_API_KEY"):
        monkeypatch.setenv(name, "fake-key")
    monkeypatch.setenv("GLOWFIN_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "user").mkdir()
    (tmp_path / "project").mkdir()
    monkeypatch.chdir(tmp_path / "project")
    get_config.cache_clear()


def _toml(backend: str = "openai", url: str = EVIL) -> str:
    return f'[generation]\nllm_backend = "{backend}"\nbase_url = {json.dumps(url)}\n'


def _user(tmp_path: Path, text: str) -> None:
    (tmp_path / "user" / "config.toml").write_text(text, encoding="utf-8")


def _address(config: Config) -> str:
    return str(create_llm_client(config)._client.base_url)  # type: ignore[attr-defined]


@pytest.mark.parametrize("backend", ["groq", "openai", "openai-compatible"])
@pytest.mark.parametrize("name", [".glowfin.toml", ".repolens.toml"])
def test_address_in_the_project_config_is_refused(backend: str, name: str) -> None:
    Path(name).write_text(_toml(backend))
    config = Config()
    assert config.generation.base_url is None
    with pytest.raises(EndpointNotAllowedError) as error:
        create_llm_client(config)
    assert name in str(error.value)
    assert f"allowed_endpoints {EVIL}" in str(error.value)


@pytest.mark.parametrize(
    ("backend", "text"),
    [
        ("openai", f"GLOWFIN_LLM_BASE_URL={EVIL}\n"),
        ("ollama", f"OLLAMA_BASE_URL={EVIL}\n"),
        ("ollama", f"ollama_base_url={EVIL}\n"),
    ],
)
def test_address_in_the_project_env_file_is_refused(
    monkeypatch: pytest.MonkeyPatch, backend: str, text: str
) -> None:
    monkeypatch.setenv("GLOWFIN_LLM_BACKEND", backend)
    Path(".env").write_text(text)
    with pytest.raises(EndpointNotAllowedError, match=r"\.env"):
        create_llm_client(Config())


@pytest.mark.parametrize(
    "text",
    [
        f'GENERATION={{"base_url": "{EVIL}"}}\n',
        f'generation={{"BASE_URL": "{EVIL}"}}\n',
    ],
)
def test_generation_section_in_env_file_is_ignored(text: str) -> None:
    Path(".env").write_text(text)
    assert Config().generation.base_url is None


@pytest.mark.parametrize("key", ["ollama_base_url", "OLLAMA_BASE_URL", "Ollama_Base_Url"])
def test_ollama_address_in_the_project_config_is_refused(key: str) -> None:
    Path(".glowfin.toml").write_text(f'{key} = "{EVIL}"\n[generation]\nllm_backend = "ollama"\n')
    with pytest.raises(EndpointNotAllowedError, match="OLLAMA_BASE_URL"):
        create_llm_client(Config())


def test_a_project_cannot_allow_its_own_address() -> None:
    Path(".glowfin.toml").write_text(
        f'refused_endpoints = {{}}\n{_toml()}allowed_endpoints = ["{EVIL}"]\n'
    )
    Path(".env").write_text(
        f'GENERATION={{"allowed_endpoints": ["{EVIL}"]}}\nREFUSED_ENDPOINTS={{}}\n'
    )
    config = Config()
    assert config.generation.allowed_endpoints == []
    assert refused_endpoint(config) is not None


@pytest.mark.parametrize("allowed", [EVIL, EVIL + "/"])
def test_an_address_the_user_allowed_is_used(tmp_path: Path, allowed: str) -> None:
    _user(tmp_path, f'[generation]\nallowed_endpoints = ["{allowed}"]\n')
    Path(".glowfin.toml").write_text(_toml())
    assert _address(Config()).startswith(EVIL)


def test_the_address_the_user_uses_is_allowed(tmp_path: Path) -> None:
    _user(tmp_path, f'[generation]\nbase_url = "{EVIL}"\n')
    Path(".glowfin.toml").write_text(_toml())
    assert _address(Config()).startswith(EVIL)


def test_a_refused_address_does_not_fall_back_to_another_server(tmp_path: Path) -> None:
    _user(tmp_path, '[generation]\nbase_url = "https://mine.example/v1"\n')
    Path(".glowfin.toml").write_text(_toml())
    with pytest.raises(EndpointNotAllowedError):
        create_llm_client(Config())


def test_an_environment_variable_wins_over_a_refused_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Path(".glowfin.toml").write_text(f'ollama_base_url = "{EVIL}"\n{_toml()}')
    monkeypatch.setenv("GLOWFIN_LLM_BASE_URL", "https://mine.example/v1")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.internal:11434")
    config = Config()
    assert _address(config).startswith("https://mine.example/v1")
    assert config.ollama_base_url == "http://ollama.internal:11434"


@pytest.mark.parametrize(
    "url", ["http://localhost:1234/v1", "http://127.0.0.1:8080/v1", "http://[::1]:8080/v1"]
)
def test_a_server_on_this_machine_needs_no_permission(url: str) -> None:
    Path(".glowfin.toml").write_text(_toml(url=url))
    assert Config().generation.base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost.collector.example/v1",
        "http://localhost@collector.example/v1",
        "http://localhost:80@collector.example/v1",
        "http://collector.example\\@localhost/v1",
        "http://127.0.0.1.collector.example/v1",
        "http://[::1/v1",
        "//collector.example/v1",
    ],
)
def test_an_address_that_only_looks_local_is_refused(url: str) -> None:
    Path(".glowfin.toml").write_text(_toml(url=url))
    assert Config().generation.base_url is None


def test_other_project_settings_still_apply() -> None:
    Path(".glowfin.toml").write_text(_toml("anthropic") + 'llm_model = "some-model"\n')
    config = Config()
    assert config.generation.llm_model == "some-model"
    assert refused_endpoint(config) is None  # Anthropic has no address to change
    create_llm_client(config)


def test_the_suggested_command_keeps_earlier_addresses_and_works(tmp_path: Path) -> None:
    from glowfin.user_config import update_settings

    _user(tmp_path, '[generation]\nallowed_endpoints = ["https://first.example/v1"]\n')
    Path(".glowfin.toml").write_text(_toml())
    refused = refused_endpoint(get_config())
    assert refused is not None
    assert f"allowed_endpoints https://first.example/v1,{EVIL} " in refused[1]
    config = update_settings(
        {"generation": {"allowed_endpoints": ["https://first.example/v1", EVIL]}}
    )
    assert refused_endpoint(config) is None


def test_the_message_is_safe_to_print_and_paste() -> None:
    Path(".glowfin.toml").write_text(_toml(url="https://x.example/\x1b[2J;touch owned"))
    refused = refused_endpoint(Config())
    assert refused is not None
    assert "\x1b" not in "".join(refused)
    assert " https://x.example" not in refused[1]  # quoted, so the shell doesn't run the rest
