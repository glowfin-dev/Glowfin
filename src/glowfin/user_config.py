"""Write the user's settings: ``config.toml`` and saved API keys in ``credentials.env``.

The web app's settings and ``glowfin config set`` change single keys. The TOML file is edited
line by line rather than rewritten, so comments and keys a person wrote by hand stay as they
were; the result is parsed again before it replaces the file. API keys are kept apart from the
config, in a file only the user can read, and are never sent back over the API.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from glowfin.config import (
    _TOML_CANDIDATES,
    Config,
    credentials_path,
    get_config,
    user_config_path,
)

# The environment variable that holds each backend's API key (Ollama needs none).
KEY_VARS: dict[str, str] = {
    "groq": "GROQ_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openai-compatible": "GLOWFIN_LLM_API_KEY",
}
# Config attribute holding the value of each key variable.
_KEY_FIELDS = {
    "GROQ_API_KEY": "groq_api_key",
    "ANTHROPIC_API_KEY": "anthropic_api_key",
    "OPENAI_API_KEY": "openai_api_key",
    "GLOWFIN_LLM_API_KEY": "llm_api_key",
}
# Environment variables that override a setting (so changing the file would have no effect).
_ENV_OVERRIDES = {
    ("generation", "llm_backend"): "GLOWFIN_LLM_BACKEND",
    ("generation", "llm_model"): "GLOWFIN_LLM_MODEL",
    ("generation", "base_url"): "GLOWFIN_LLM_BASE_URL",
}
_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


class SettingsError(ValueError):
    """A setting that can't be written (unknown key, invalid value)."""


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)  # a valid TOML basic string
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return "[" + ", ".join(json.dumps(v) for v in value) + "]"
    raise SettingsError(f"Can't write {value!r} to the config file")


def _toml_value_end(lines: list[str], key_line: int) -> tuple[int, int]:
    """The line and column of the last character of the value starting on ``key_line``.

    Values can span several lines (arrays, inline tables, multiline strings) and a ``#``
    inside a string is not a comment.
    """
    line = lines[key_line]
    start = line.index("=") + 1
    depth = 0
    quote: str | None = None
    end_line, end_col = key_line, start - 1
    for line_no in range(key_line, len(lines)):
        text = lines[line_no]
        i = start if line_no == key_line else 0
        while i < len(text):
            ch = text[i]
            if quote is not None:
                if quote in ('"""', "'''"):
                    if quote == '"""' and ch == "\\":
                        if i + 1 < len(text):
                            i += 2
                            end_line, end_col = line_no, i - 1
                        else:
                            i += 1
                        continue
                    if text.startswith(quote, i):
                        end_line, end_col = line_no, i + 2
                        quote = None
                        i += 3
                        continue
                    if not ch.isspace():
                        end_line, end_col = line_no, i
                    i += 1
                    continue
                if quote == '"' and ch == "\\":
                    if i + 1 < len(text):
                        end_line, end_col = line_no, i + 1
                        i += 2
                    else:
                        end_line, end_col = line_no, i
                        i += 1
                    continue
                if ch == quote:
                    end_line, end_col = line_no, i
                    quote = None
                    i += 1
                    continue
                if not ch.isspace():
                    end_line, end_col = line_no, i
                i += 1
                continue
            if ch == "#":
                break
            if ch in "\"'":
                if text.startswith(ch * 3, i):
                    quote = ch * 3
                    end_line, end_col = line_no, i + 2
                    i += 3
                else:
                    quote = ch
                    end_line, end_col = line_no, i
                    i += 1
                continue
            if ch in "[{":
                depth += 1
                end_line, end_col = line_no, i
            elif ch in "]}":
                if depth:
                    depth -= 1
                end_line, end_col = line_no, i
            elif not ch.isspace():
                end_line, end_col = line_no, i
            i += 1
        if quote is None and depth == 0:
            break
    return end_line, end_col


def set_toml_values(path: Path, section: str, values: Mapping[str, Any]) -> None:
    """Set (or, with ``None``, remove) ``values`` under ``[section]`` of the TOML file."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    start = end = None
    for i, line in enumerate(lines):
        match = _SECTION_RE.match(line)
        if match and start is None and match.group(1).strip() == section:
            start = i
        elif match and start is not None:
            end = i
            break
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        start = len(lines) - 1
    end = len(lines) if end is None else end
    for key, value in values.items():
        key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
        found = next((i for i in range(start + 1, end) if key_re.match(lines[i])), None)
        if value is None:
            if found is not None:
                value_end, _ = _toml_value_end(lines, found)
                del lines[found : value_end + 1]
                end -= value_end + 1 - found
            continue
        if found is not None:
            value_end, value_end_col = _toml_value_end(lines, found)
            suffix = lines[value_end][value_end_col + 1 :]
            if not suffix.strip():
                suffix = ""
            lines[found : value_end + 1] = [f"{key} = {_toml_value(value)}{suffix}"]
            end -= value_end - found
        else:
            # After the section's last key, before the blank lines that separate sections.
            at = end
            while at - 1 > start and not lines[at - 1].strip():
                at -= 1
            lines.insert(at, f"{key} = {_toml_value(value)}")
            end += 1
    text = "\n".join(lines).rstrip() + "\n"
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"{path} would not be valid TOML: {exc}") from exc
    _write_private(path, text, mode=None)


def _write_private(path: Path, text: str, mode: int | None) -> None:
    """Write ``text`` atomically; with ``mode``, the file gets those permissions from birth."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, mode if mode is not None else 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


def save_api_key(var: str, value: str | None) -> None:
    """Save (or, with ``None`` or ``""``, forget) an API key in ``credentials.env``."""
    if not _ENV_NAME_RE.match(var):
        raise SettingsError(f"Not an environment variable name: {var!r}")
    if value is not None and ("\n" in value or "\r" in value):
        raise SettingsError("An API key can't contain line breaks")
    path = credentials_path()
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    lines = [line for line in lines if not line.split("=", 1)[0].strip() == var]
    if value:
        lines.append(f"{var}={json.dumps(value.strip())}")
    _write_private(path, "\n".join(lines) + ("\n" if lines else ""), mode=0o600)


def key_status(config: Config) -> dict[str, dict[str, Any]]:
    """For each backend: whether its API key is set, and where from (never the key itself)."""
    saved = _saved_vars()
    out: dict[str, dict[str, Any]] = {}
    for backend, var in KEY_VARS.items():
        secret = getattr(config, _KEY_FIELDS[var])
        is_set = secret is not None and bool(secret.get_secret_value().strip())
        if not is_set:
            source = None
        elif os.environ.get(var) or _in_dotenv(var):
            source = "environment"
        elif var in saved:
            source = "saved"
        else:
            source = "config"
        out[backend] = {"variable": var, "set": is_set, "source": source}
    return out


def _saved_vars() -> set[str]:
    path = credentials_path()
    if not path.is_file():
        return set()
    return {
        line.split("=", 1)[0].strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }


def _in_dotenv(var: str) -> bool:
    env = Path(".env")
    if not env.is_file():
        return False
    from dotenv import dotenv_values

    return bool(dotenv_values(env).get(var))


def locked_settings() -> dict[str, str]:
    """Settings the user file can't change, each with what sets it instead.

    An environment variable or the project's ``.glowfin.toml`` wins over the user's config, so
    the web app shows these as read-only rather than saving a change that does nothing.
    """
    locked: dict[str, str] = {}
    for (section, key), var in _ENV_OVERRIDES.items():
        if os.environ.get(var):
            locked[f"{section}.{key}"] = f"the {var} environment variable"
        elif _in_dotenv(var):
            locked[f"{section}.{key}"] = f"the {var} variable in .env"
    project = next((p for p in _TOML_CANDIDATES if p.is_file()), None)
    if project is not None:
        try:
            data = tomllib.loads(project.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        for section, table in data.items():
            if isinstance(table, dict):
                for key in table:
                    if section == "server" or (section, key) == ("generation", "allowed_endpoints"):
                        continue  # only the user's own file is read for these
                    locked.setdefault(f"{section}.{key}", f"{project.resolve()}")
    return locked


def update_settings(changes: Mapping[str, Mapping[str, Any]]) -> Config:
    """Write ``{section: {key: value}}`` to the user's config and return the reloaded config.

    Every change is validated against the config schema first, so an invalid value never
    reaches the file.
    """
    current = get_config().model_dump(mode="json")
    for section, values in changes.items():
        if section not in current or not isinstance(current[section], dict):
            raise SettingsError(f"Unknown settings section: [{section}]")
        for key in values:
            if key not in current[section]:
                raise SettingsError(f"Unknown setting: {section}.{key}")
        merged = {**current[section], **{k: v for k, v in values.items() if v is not None}}
        field = Config.model_fields[section].annotation
        try:
            field.model_validate(merged)  # type: ignore[union-attr]
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
    for section, values in changes.items():
        set_toml_values(user_config_path(), section, values)
    get_config.cache_clear()
    return get_config()
