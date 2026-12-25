"""Application configuration.

A single :class:`Config` object is the source of truth for every tunable in Glowfin.
Values are resolved with the following precedence (highest first):

1. Explicit constructor arguments.
2. Environment variables (and a ``.env`` file).
3. API keys saved from the web app or ``glowfin config set`` (``~/.glowfin/credentials.env``).
4. The project's ``.glowfin.toml``, then the user's ``~/.glowfin/config.toml`` (a key set in
   the project file wins over the same key in the user file).
5. The defaults declared on the models below.

``GLOWFIN_CONFIG_DIR`` moves the user files (``config.toml``, ``credentials.env``) elsewhere.

Glowfin was called RepoLens before 0.2. The old names (``.repolens.toml``,
``~/.repolens``, ``REPOLENS_*`` variables, ``.repolensignore``) are still honoured, after
the new ones, so upgrading never silently drops a user's settings or indexes.

The default LLM backend is **Groq** (a free, OpenAI-compatible hosted tier) so Glowfin
works out of the box without a paid API key. Embedding/reranker/NLI models run locally.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

LLMBackend = Literal["groq", "anthropic", "openai", "openai-compatible", "ollama"]
Effort = Literal["low", "medium", "high"]

# The project's config file, in priority order (the first that exists is read).
_TOML_CANDIDATES = (
    Path(".glowfin.toml"),
    Path(".repolens.toml"),  # pre-rename name
)

_DATA_DIR = Path("~/.glowfin")
_LEGACY_DATA_DIR = Path("~/.repolens")


def config_dir() -> Path:
    """Where the user's own settings live: ``GLOWFIN_CONFIG_DIR``, else ``~/.glowfin``."""
    custom = os.environ.get("GLOWFIN_CONFIG_DIR", "").strip()
    return Path(custom).expanduser() if custom else Path.home() / ".glowfin"


def user_config_path() -> Path:
    """The user's config file (written by the web app's settings and ``glowfin config set``)."""
    return config_dir() / "config.toml"


def credentials_path() -> Path:
    """API keys saved from the web app or the CLI, as ``NAME=value`` lines (mode 0600)."""
    return config_dir() / "credentials.env"


def _resolve_toml_path() -> Path | None:
    """The project's config file, or ``None`` if there is none."""
    for candidate in _TOML_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _resolve_user_toml_path() -> Path | None:
    """The user's config file, or ``None`` if there is none."""
    for candidate in (user_config_path(), Path.home() / ".repolens" / "config.toml"):
        if candidate.is_file():
            return candidate
    return None


def _default_data_dir() -> Path:
    """``~/.glowfin``, unless only a pre-rename ``~/.repolens`` holds indexes.

    Keeping the old directory in that case means indexes built before the rename stay usable
    without a silent re-index (or a surprise move of the user's data). What decides is where
    the indexes are, not which folder exists: saving a setting creates ``~/.glowfin`` (the
    settings live there too), and that must not switch the data to an empty folder.
    """
    current, legacy = _DATA_DIR.expanduser(), _LEGACY_DATA_DIR.expanduser()
    # A database is a file: a folder that happens to have its name holds no indexes.
    if not (current / "metadata.db").is_file() and (legacy / "metadata.db").is_file():
        return legacy
    return current


class IndexConfig(BaseModel):
    """``[index]``: ingestion and embedding settings."""

    languages: list[str] = Field(
        default_factory=lambda: [
            "python",
            "go",
            "javascript",
            "typescript",
            "rust",
            "c",
            "cpp",
            "java",
            "ruby",
            "php",
            "csharp",
            "kotlin",
            "swift",
            "objc",
            "bash",
            "ocaml",
            "sql",
            "dart",
        ]
    )
    # Also index docs, configuration and build files (README, docs/, pyproject.toml, Dockerfile,
    # Makefile, CI workflows, notebooks) so setup questions can be answered. Code is still
    # preferred for questions about behaviour.
    include_docs: bool = True
    embedding_model: str = "jinaai/jina-embeddings-v2-small-en"
    max_chunk_tokens: int = Field(default=512, gt=0)
    # For definitions too long for one chunk: a window's last lines, at least this many tokens of
    # them, are repeated at the start of the next window.
    chunk_overlap_tokens: int = Field(default=0, ge=0)
    ignore_file: str = ".glowfinignore"
    # Also make tests, fixtures and test data searchable by meaning. Off by default: in many
    # projects they are half of the code, so embedding them doubles the indexing time, while
    # questions are rarely about them and they stay searchable by words and names.
    embed_tests: bool = False


class RetrievalConfig(BaseModel):
    """``[retrieval]``: hybrid search and reranking settings."""

    top_k_dense: int = Field(default=20, gt=0)
    top_k_bm25: int = Field(default=20, gt=0)
    top_k_rerank: int = Field(default=8, gt=0)
    # Reranking runs in two stages: `reranker` scores every candidate quickly, then
    # `precise_reranker` (slower, more accurate) re-scores the best `precise_rerank_top`.
    # Set `precise_reranker = ""` to skip the second stage.
    reranker: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    precise_reranker: str = "Alibaba-NLP/gte-reranker-modernbert-base"
    precise_rerank_top: int = Field(default=10, ge=1)
    # Add the callers and callees of the top candidates before reranking (1) or not (0). Off by
    # default: it didn't find more answers on the retrieval benchmark and costs ~0.4 s/question.
    graph_expansion_hops: int = Field(default=0, ge=0)
    # Upper bound on code sent to the LLM per question (estimated at 4 characters per token; real
    # counts run higher for code). At 2000 an answer costs about a quarter fewer tokens, but on
    # the answer benchmark 3 more of 18 answers missed the code that answers the question.
    max_context_tokens: int = Field(default=3000, ge=500)


class GenerationConfig(BaseModel):
    """``[generation]``: LLM backend and answer-verification settings."""

    llm_backend: LLMBackend = "groq"
    llm_model: str = "openai/gpt-oss-120b"
    # Endpoint for `openai-compatible` (OpenRouter, Gemini, LM Studio, vLLM, llama.cpp, ...);
    # also overrides the Groq or OpenAI endpoint when set.
    base_url: str | None = None
    # Model to switch to when the provider reports the daily quota for `llm_model` is used up.
    # Unset: openai/gpt-oss-20b on Groq (it has its own quota), none elsewhere. "" disables it.
    fallback_model: str | None = None
    # Reasoning effort for models that take one (gpt-oss, o-series). Unset: the provider's
    # default. Reasoning tokens count against rate limits.
    reasoning_effort: Effort | None = None
    max_answer_tokens: int = Field(default=2048, gt=0)
    max_retries: int = Field(default=2, ge=0)
    grounding_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    # Mask API keys, tokens and private keys in code excerpts before they reach a hosted LLM
    # (Groq, Anthropic, OpenAI). Ollama runs locally, so nothing is masked for it.
    redact_secrets: bool = True
    # Stop asking the LLM once this many tokens (prompt + completion, minus cached prompt
    # tokens) were spent today. 0 means no limit.
    daily_token_budget: int = Field(default=0, ge=0)


class DriftConfig(BaseModel):
    """``[drift]``: documentation-drift detection settings."""

    # `glowfin drift` always behaves as with `--ci`: exit 1 on stale or contradicted docs
    # (at `fail_on` confidence or above).
    ci_mode: bool = False
    # (`severity_threshold` from 0.1 was never applied; it is still accepted and ignored.)
    # Most statements the LLM check looks at per run (the zero-token checks see them all).
    # Values and limits come first; verdicts are cached, so later runs only pay for changes.
    max_llm_statements: int = Field(default=60, ge=0)
    # The least certain findings a report lists ("high", "medium" or "low"); the rest are
    # counted. "low" findings are names the project only used (often another library's).
    min_confidence: Literal["high", "medium", "low"] = "medium"
    # The least certain findings that fail `--ci`: "high" ones have hard evidence (the commit
    # that removed the name, a default the code sets differently).
    fail_on: Literal["high", "medium", "low"] = "high"


Editor = Literal["vscode", "cursor", "windsurf", "zed", "idea", "pycharm", "sublime", "none"]


class UIConfig(BaseModel):
    """``[ui]``: how the web app and the CLI link to code."""

    # "Open in editor" links (web app) and clickable citations (CLI) open files in this editor.
    # "none" shows plain file paths.
    editor: Editor = "vscode"


class ServerConfig(BaseModel):
    """``[server]``: who may use ``glowfin serve`` besides a browser on this machine.

    By default only ``localhost`` requests from the bundled web app are accepted. Add host names
    (for a LAN address or reverse proxy) or browser origins (for a separately hosted frontend)
    here, and set ``GLOWFIN_API_TOKEN`` whenever the server is reachable from the network.
    """

    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)


class Config(BaseSettings):
    """Top-level configuration object loaded from env, ``.env`` and ``.glowfin.toml``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # Compose passes empty strings for unset provider keys.
        extra="ignore",
        case_sensitive=False,
    )

    # --- Runtime / storage ---------------------------------------------------
    data_dir: Path = Field(
        default_factory=_default_data_dir,
        validation_alias=AliasChoices("GLOWFIN_DATA_DIR", "REPOLENS_DATA_DIR", "data_dir"),
    )
    log_level: str = Field(
        default="INFO",
        validation_alias=AliasChoices("GLOWFIN_LOG_LEVEL", "REPOLENS_LOG_LEVEL", "log_level"),
    )

    # --- LLM credentials -----------------------------------------------------
    groq_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GROQ_API_KEY", "groq_api_key")
    )
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ANTHROPIC_API_KEY", "anthropic_api_key")
    )
    openai_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("OPENAI_API_KEY", "openai_api_key")
    )
    llm_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GLOWFIN_LLM_API_KEY", "llm_api_key")
    )
    ollama_base_url: str = Field(
        default="http://localhost:11434",
        validation_alias=AliasChoices("OLLAMA_BASE_URL", "ollama_base_url"),
    )

    # --- Server access --------------------------------------------------------
    api_token: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GLOWFIN_API_TOKEN", "api_token")
    )

    # --- Nested sections (populated from the TOML tables) --------------------
    index: IndexConfig = Field(default_factory=IndexConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    drift: DriftConfig = Field(default_factory=DriftConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    ui: UIConfig = Field(default_factory=UIConfig)

    @field_validator("data_dir", mode="after")
    @classmethod
    def _expand_data_dir(cls, value: Path) -> Path:
        """Expand ``~`` and make the data directory absolute."""
        return value.expanduser()

    @field_validator("api_token", mode="after")
    @classmethod
    def _blank_token_is_none(cls, value: SecretStr | None) -> SecretStr | None:
        """An empty ``GLOWFIN_API_TOKEN=`` (as docker-compose passes when unset) means no token."""
        return value if value is not None and value.get_secret_value().strip() else None

    @field_validator("log_level", mode="after")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        return value.upper()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Highest priority first: arguments, env, ``.env``, saved keys, project and user TOML.

        pydantic-settings merges the sources key by key, so the project file only overrides the
        keys it sets and the rest still come from the user file.
        """
        sources: list[PydanticBaseSettingsSource] = [
            init_settings,
            _LLMEnvSource(settings_cls),
            env_settings,
            dotenv_settings,
        ]
        if credentials_path().is_file():
            sources.append(DotEnvSettingsSource(settings_cls, env_file=credentials_path()))
        for toml_path in (_resolve_toml_path(), _resolve_user_toml_path()):
            if toml_path is not None:
                sources.append(TomlConfigSettingsSource(settings_cls, toml_file=toml_path))
        sources.append(file_secret_settings)
        return tuple(sources)


# Environment variables that override `[generation]` keys, so the backend and model can be
# switched per shell or per container without editing a config file.
_LLM_ENV_VARS = {
    "GLOWFIN_LLM_BACKEND": "llm_backend",
    "GLOWFIN_LLM_MODEL": "llm_model",
    "GLOWFIN_LLM_BASE_URL": "base_url",
}


class _LLMEnvSource(PydanticBaseSettingsSource):
    """Reads ``GLOWFIN_LLM_*`` from the environment (or ``.env``) into ``[generation]``."""

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ returns the whole mapping

    def __call__(self) -> dict[str, Any]:
        from dotenv import dotenv_values

        values: dict[str, str | None] = {}
        if Path(".env").is_file():
            values.update(dotenv_values(".env"))
        generation = {
            key: value
            for var, key in _LLM_ENV_VARS.items()
            if (value := os.environ.get(var) or values.get(var))
        }
        return {"generation": generation} if generation else {}


@lru_cache(maxsize=1)
def get_config() -> Config:
    """Return the cached, validated application configuration.

    Cached so the TOML/env files are read only once per process. Call
    :func:`get_config.cache_clear` (e.g. in tests) to force a reload.
    """
    return Config()
