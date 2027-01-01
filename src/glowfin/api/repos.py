"""Repository management endpoints: add, list, get, delete, and indexing progress (SSE)."""

from __future__ import annotations

import asyncio
import threading
import uuid
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, model_validator
from sse_starlette.sse import EventSourceResponse

from glowfin.api.deps import get_repo, get_state
from glowfin.api.engine import AppState, IndexFeed, sse
from glowfin.api.security import is_safe_clone_url
from glowfin.storage.pipeline import IndexBusyError, IndexProgress, repo_lock
from glowfin.storage.snapshots import SnapshotError, checkout_ref, is_snapshot
from glowfin.storage.sources import (
    CloneError,
    clone_dir,
    clone_repository,
    is_clone,
    remove_repo,
    repo_name_from_url,
    update_clone,
)
from glowfin.utils.files import remove_tree
from glowfin.utils.links import forge_for
from glowfin.utils.logger import get_logger

logger = get_logger("api.repos")

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from glowfin.storage.metadata import RepoRecord

router = APIRouter(prefix="/api/repos", tags=["repos"])

_TERMINAL = {"done", "error"}
_ALREADY_INDEXING = "The repository is already being indexed"
# Between looks at a run in another process, which sends this server no events.
_POLL_SECONDS = 1.0


class AddRepoRequest(BaseModel):
    """Request body for adding a repository (a local path or a clone URL)."""

    name: str | None = None
    path: str | None = None
    url: str | None = None
    # A tag, branch or commit of the local `path` to index instead of its working tree.
    ref: str | None = None

    @model_validator(mode="after")
    def _require_source(self) -> AddRepoRequest:
        if not self.path and not self.url:
            raise ValueError("either 'path' or 'url' is required")
        return self


def _is_indexing(state: AppState, repo_id: str) -> bool:
    return repo_id in state.index_jobs or state.pipeline.is_indexing(repo_id)


def _refuse_if_indexing(state: AppState, repo_id: str) -> None:
    if _is_indexing(state, repo_id):
        raise HTTPException(status.HTTP_409_CONFLICT, _ALREADY_INDEXING)


def _mark_pending(state: AppState, repo_id: str, name: str, source: str) -> RepoRecord:
    """Register the run about to start. Under the lock, so that it can't overwrite the status of
    a run in another process."""
    _refuse_if_indexing(state, repo_id)
    try:
        with repo_lock(state.data_dir, repo_id, name):
            return state.metadata.upsert_repo(repo_id, name, source, status="pending")
    except IndexBusyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _ALREADY_INDEXING) from exc


def _ended(record: RepoRecord) -> RepoRecord:
    """``record`` when nothing is indexing it: a crash leaves it marked as being indexed."""
    if record.status not in ("pending", "indexing"):
        return record
    return replace(record, status="error", error="Indexing was interrupted. Index it again.")


def _current(state: AppState, record: RepoRecord) -> RepoRecord:
    if record.status not in ("pending", "indexing") or _is_indexing(state, record.id):
        return record
    # Read again: the run may have ended normally since ``record`` was read.
    return _ended(state.metadata.get_repo(record.id) or record)


def repo_dict(state: AppState, record: RepoRecord) -> dict[str, Any]:
    """A repo as the API returns it: its record, where it is hosted, and indexing progress."""
    data = asdict(record)
    forge = forge_for(str(Path(record.source).resolve())) if record.source else None
    data["web_url"] = forge.web_url if forge else None
    data["forge"] = forge.kind if forge else None
    # Also while a ready repo is still being embedded (stage "embed").
    data["progress"] = state.index_progress.get(record.id)
    return data


async def _resolve_source(state: AppState, req: AddRepoRequest, repo_id: str) -> tuple[str, str]:
    """Return ``(source_path, name)`` for the request, cloning a URL if needed."""
    if req.path:
        root = Path(req.path).expanduser().resolve()
        if not root.is_dir():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Not a directory: {root}")
        if req.ref:
            try:
                snapshot, _ = await asyncio.to_thread(checkout_ref, root, req.ref, state.data_dir)
            except SnapshotError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
            return str(snapshot), req.name or f"{root.name}@{req.ref}"
        return str(root), req.name or root.name

    assert req.url is not None  # guaranteed by AddRepoRequest validator
    if not is_safe_clone_url(req.url):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Only https://, ssh:// and git@host:path URLs can be cloned.",
        )
    target = clone_dir(state.data_dir, repo_id)
    try:
        await asyncio.to_thread(clone_repository, req.url, target)
    except CloneError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return str(target), req.name or repo_name_from_url(req.url)


def _start_index(state: AppState, repo_id: str, source: str, name: str) -> None:
    """Index in the background (one job per repo), publishing progress to the repo's feed."""
    feed = IndexFeed()
    state.index_feeds[repo_id] = feed
    stop = threading.Event()
    task = asyncio.create_task(_run_index(state, repo_id, source, name, feed, stop))
    state.index_jobs[repo_id] = (task, stop)


async def _run_index(
    state: AppState,
    repo_id: str,
    source: str,
    name: str,
    feed: IndexFeed,
    stop: threading.Event,
) -> None:
    loop = asyncio.get_running_loop()

    def on_progress(event: IndexProgress) -> None:
        data = asdict(event)
        if data.get("stage") in _TERMINAL:
            # Cleared before the event goes out: a client that reads the repository as soon as
            # the stream ends must not see the finished job as still in progress.
            state.index_progress.pop(repo_id, None)
        else:
            state.index_progress[repo_id] = data
        loop.call_soon_threadsafe(feed.publish, data)

    try:
        await asyncio.to_thread(state.pipeline.index, source, repo_id, name, on_progress, stop=stop)
        feed.publish({"stage": "done", "message": "Indexing complete"})
    except Exception as exc:  # noqa: BLE001 - already logged + marked errored by pipeline.index()
        feed.publish({"stage": "error", "message": str(exc)})
    finally:
        state.index_progress.pop(repo_id, None)
        if state.index_feeds.get(repo_id) is feed:
            del state.index_feeds[repo_id]
        if state.index_jobs.get(repo_id, (None, None))[1] is stop:
            del state.index_jobs[repo_id]


@router.post("", status_code=status.HTTP_201_CREATED)
async def add_repo(req: AddRepoRequest, state: AppState = Depends(get_state)) -> dict[str, Any]:
    """Register a repo and kick off background indexing.

    Adding a local path that is already registered re-indexes that repo in place (same id, so
    its conversations and drift history are kept) rather than creating a duplicate.
    """
    repo_id = str(uuid.uuid4())
    source, name = await _resolve_source(state, req, repo_id)
    existing = state.metadata.find_repo_by_source(source) if req.path else None
    replaced = None
    if existing is None and req.path and req.ref:
        # The same version again (a branch that moved on) updates that repository rather than
        # adding a second one with its name; its previous snapshot goes.
        existing = next(
            (
                r
                for r in state.metadata.list_repos()
                if r.name == name and is_snapshot(r.source, state.data_dir)
            ),
            None,
        )
        replaced = existing.source if existing is not None else None
    if existing is not None:
        repo_id, name = existing.id, req.name or existing.name
    record = _mark_pending(state, repo_id, name, source)
    if replaced and replaced != source:
        remove_tree(replaced)
    _start_index(state, repo_id, source, name)
    return repo_dict(state, record)


@router.get("")
async def list_repos(state: AppState = Depends(get_state)) -> list[dict[str, Any]]:
    return [repo_dict(state, _current(state, r)) for r in state.metadata.list_repos()]


@router.get("/{repo_id}")
async def get_repo_details(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> dict[str, Any]:
    return repo_dict(state, _current(state, repo))


@router.post("/{repo_id}/reindex", status_code=status.HTTP_202_ACCEPTED)
async def reindex_repo(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> dict[str, Any]:
    """Index the repository again (only files that changed are re-read)."""
    _refuse_if_indexing(state, repo.id)
    if not Path(repo.source).is_dir():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{repo.source} no longer exists")
    if is_clone(repo.source, state.data_dir):
        # A clone made from a URL: index the latest commits, as `glowfin index <url>` does.
        problem = await asyncio.to_thread(update_clone, Path(repo.source))
        if problem:
            logger.warning("Couldn't pull the latest commits of %s: %s", repo.name, problem)
    record = _mark_pending(state, repo.id, repo.name, repo.source)
    _start_index(state, repo.id, repo.source, repo.name)
    return repo_dict(state, record)


@router.delete("/{repo_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_repo(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> None:
    await state.stop_indexing(repo.id)  # its files can't be removed while they are written
    state.index_feeds.pop(repo.id, None)
    await asyncio.to_thread(remove_repo, state.metadata, state.data_dir, repo)


@router.get("/{repo_id}/index")
async def index_progress(
    repo: RepoRecord = Depends(get_repo), state: AppState = Depends(get_state)
) -> EventSourceResponse:
    """Stream indexing progress for a repo as SSE events."""
    feed = state.index_feeds.get(repo.id)
    return EventSourceResponse(_follow(feed) if feed else _outcome(state, repo.id))


async def _follow(feed: IndexFeed) -> AsyncIterator[dict[str, str]]:
    """Every event of a run in this server, from its first."""
    sent = 0
    while True:
        while sent < len(feed.events):
            event = feed.events[sent]
            sent += 1
            stage = event.get("stage", "progress")
            yield sse(stage if stage in _TERMINAL else "progress", event)
            if stage in _TERMINAL:
                return
        await feed.changed.wait()


async def _outcome(state: AppState, repo_id: str) -> AsyncIterator[dict[str, str]]:
    """How the last run ended, once no other process is indexing the repository."""
    while True:
        repo = state.metadata.get_repo(repo_id)
        if repo is None:
            yield sse("error", {"stage": "error", "message": "The repository was removed"})
            return
        # A run writes to the record when it starts, so none was going on if the lock was free
        # and the record is still the same.
        if not _is_indexing(state, repo_id) and state.metadata.get_repo(repo_id) == repo:
            repo = _ended(repo)
            stage = "error" if repo.status == "error" else "done"
            yield sse(stage, {"stage": stage, "message": repo.error or "Indexing complete"})
            return
        await asyncio.sleep(_POLL_SECONDS)
