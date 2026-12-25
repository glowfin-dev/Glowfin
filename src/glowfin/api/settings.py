"""App-wide settings, token usage and local models.

``GET /api/settings`` describes the LLM setup without ever returning a key; ``PUT`` saves
changes to the user's config (and keys to ``credentials.env``) and applies them to the running
server. ``/api/usage`` feeds the usage meter, ``/api/models`` the first-run model download.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from glowfin.api.deps import get_state
from glowfin.api.engine import AppState, sse
from glowfin.config import (
    Editor,
    LLMBackend,
    credentials_path,
    refused_endpoint,
    user_config_path,
)
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from glowfin.config import Config

logger = get_logger("api.settings")

router = APIRouter(prefix="/api", tags=["settings"])


def _settings(config: Config) -> dict[str, Any]:
    from glowfin.user_config import key_status, locked_settings

    gen = config.generation
    return {
        "generation": {
            "llm_backend": gen.llm_backend,
            "llm_model": gen.llm_model,
            "base_url": gen.base_url,
            "fallback_model": gen.fallback_model,
            "daily_token_budget": gen.daily_token_budget,
        },
        "ui": {"editor": config.ui.editor},
        "keys": key_status(config),
        "locked": locked_settings(),
        "files": {"config": str(user_config_path()), "credentials": str(credentials_path())},
        "llm_ready": llm_ready(config),
        # Set when the project's own files name a server the user hasn't allowed.
        "llm_refused": " ".join(refused_endpoint(config) or ()) or None,
    }


def llm_ready(config: Config) -> bool:
    """Whether the configured backend has what it needs to answer (key or local server)."""
    from glowfin.user_config import key_status

    gen = config.generation
    if refused_endpoint(config) is not None:
        return False
    if gen.llm_backend == "ollama":
        return True
    if gen.llm_backend == "openai-compatible":
        return bool(gen.base_url)
    return bool(key_status(config)[gen.llm_backend]["set"])


@router.get("/settings")
async def get_settings(state: AppState = Depends(get_state)) -> dict[str, Any]:
    return _settings(state.config)


class GenerationChanges(BaseModel):
    llm_backend: LLMBackend | None = None
    llm_model: str | None = Field(default=None, min_length=1, max_length=200)
    # "" removes the setting (back to the backend's default endpoint).
    base_url: str | None = Field(default=None, max_length=500)
    daily_token_budget: int | None = Field(default=None, ge=0)


class SettingsChanges(BaseModel):
    generation: GenerationChanges | None = None
    editor: Editor | None = None
    # A key for ``api_key_backend`` (default: the backend being set, else the current one).
    api_key: str | None = Field(default=None, max_length=500)
    api_key_backend: LLMBackend | None = None


@router.put("/settings")
async def put_settings(
    changes: SettingsChanges, state: AppState = Depends(get_state)
) -> dict[str, Any]:
    """Save settings to the user's config, apply them now, and return the new settings."""
    from glowfin.user_config import KEY_VARS, SettingsError, save_api_key, update_settings

    sections: dict[str, dict[str, Any]] = {}
    if changes.generation is not None:
        values = changes.generation.model_dump(exclude_unset=True)
        if "base_url" in values and not (values["base_url"] or "").strip():
            values["base_url"] = None
        if values:
            sections["generation"] = values
    if changes.editor is not None:
        sections["ui"] = {"editor": changes.editor}
    try:
        if changes.api_key is not None:
            backend = (
                changes.api_key_backend
                or (changes.generation.llm_backend if changes.generation else None)
                or state.config.generation.llm_backend
            )
            var = KEY_VARS.get(backend)
            if var is None:
                raise SettingsError(f"The {backend} backend doesn't use an API key.")
            await asyncio.to_thread(save_api_key, var, changes.api_key)
        config = await asyncio.to_thread(update_settings, sections)
    except SettingsError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    # Only settings read at request time change here: the LLM, the budget and the editor.
    state.config = config
    logger.info("Settings updated: %s", ", ".join(sorted(sections)) or "API key")
    return _settings(config)


@router.get("/usage")
async def usage(state: AppState = Depends(get_state)) -> dict[str, Any]:
    """Today's LLM tokens (UTC day) per model, and the daily budget if one is set."""
    rows = state.metadata.usage_by_model()
    billed = sum(r["prompt_tokens"] + r["completion_tokens"] - r["cached_tokens"] for r in rows)
    return {
        "billed_tokens": billed,
        "budget": state.config.generation.daily_token_budget,
        "models": rows,
    }


def _model_rows(config: Config) -> list[dict[str, Any]]:
    from glowfin.models import configured_models
    from glowfin.models.store import cached_files

    rows = []
    for spec in configured_models(config):
        files = cached_files(spec)
        ready = all(name in files for name in spec.required_files)
        rows.append(
            {
                "name": spec.name,
                "role": spec.role,
                "ready": ready,
                "bytes": sum(p.stat().st_size for p in files.values()) if ready else 0,
            }
        )
    return rows


@router.get("/models")
async def models(state: AppState = Depends(get_state)) -> dict[str, Any]:
    rows = await asyncio.to_thread(_model_rows, state.config)
    return {"models": rows, "ready": all(r["ready"] for r in rows)}


@router.post("/models/pull")
async def pull_models(state: AppState = Depends(get_state)) -> EventSourceResponse:
    """Download the missing local models, streaming one ``progress`` event per model."""
    return EventSourceResponse(_pull_events(state.config))


async def _pull_events(config: Config) -> AsyncIterator[dict[str, str]]:
    from glowfin.models import ModelNotAvailableError, configured_models, download, is_cached

    specs = configured_models(config)
    missing = [s for s in specs if not await asyncio.to_thread(is_cached, s)]
    for n, spec in enumerate(missing, start=1):
        yield sse(
            "progress",
            {
                "stage": "download",
                "message": f"Downloading {spec.name} ({spec.role})",
                "current": n - 1,
                "total": len(missing),
            },
        )
        try:
            await asyncio.to_thread(download, spec)
        except ModelNotAvailableError as exc:
            yield sse("error", {"message": str(exc)})
            return
    yield sse(
        "progress",
        {
            "stage": "done",
            "message": "Models ready",
            "current": len(missing),
            "total": len(missing),
        },
    )
    yield sse("done", {"downloaded": len(missing)})
