"""Drift-detection endpoints: run a check, fetch the latest report, stream progress, and
suppress (or restore) a finding."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from glowfin.api.deps import get_repo, get_state
from glowfin.api.engine import (
    AppState,
    IndexOutdatedError,
    LLMUnavailableError,
    drift_events,
    run_drift,
    suppress_drift_finding,
)
from glowfin.drift.docset import DriftConfigError

if TYPE_CHECKING:
    from glowfin.storage.metadata import RepoRecord

router = APIRouter(prefix="/api/repos", tags=["drift"])


def _require_ready(repo: RepoRecord) -> None:
    if repo.status != "ready":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Repo {repo.id!r} is not ready (status: {repo.status})",
        )


@router.post("/{repo_id}/drift")
async def run_drift_check(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> dict[str, Any]:
    """Run drift detection and return the report (also cached as the latest report)."""
    _require_ready(repo)
    try:
        reporter = await run_drift(state, repo)
    except IndexOutdatedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except DriftConfigError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except LLMUnavailableError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return reporter.to_json()


@router.get("/{repo_id}/drift/latest")
async def latest_drift(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> dict[str, Any]:
    """Return the most recent drift report for a repo."""
    report = state.metadata.latest_drift_report(repo.id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No drift report yet; run a check first")
    return report


@router.get("/{repo_id}/drift/stream")
async def drift_stream(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> EventSourceResponse:
    """Run drift detection, streaming progress events and a final report."""
    _require_ready(repo)
    return EventSourceResponse(drift_events(state, repo))


class SuppressRequest(BaseModel):
    fingerprint: str = Field(min_length=1, max_length=64)
    suppressed: bool = True


@router.post("/{repo_id}/drift/suppress")
async def suppress_finding(
    body: SuppressRequest,
    repo: RepoRecord = Depends(get_repo),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    """Dismiss a finding (or restore it with ``suppressed: false``); it stays dismissed in later
    runs. Returns the updated latest report."""
    try:
        report = suppress_drift_finding(state, repo, body.fingerprint, body.suppressed)
    except DriftConfigError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No drift report yet; run a check first")
    return report
