"""Question-answering endpoint: streams grounded answer tokens + citations over SSE.

Every question and answer is saved to a conversation (a new one unless ``conversation_id`` is
given), so history survives reloads and restarts. The stream opens with a ``conversation``
event carrying the conversation id, and a ``message`` event with the saved answer's id follows
``done`` (for feedback). ``regenerate`` answers the conversation's last question again, in
place of its last answer.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator
from sse_starlette.sse import EventSourceResponse

from glowfin.api.deps import get_repo, get_state
from glowfin.api.engine import AppState, Focus, answer_events, sse
from glowfin.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from glowfin.storage.metadata import Conversation, Message, RepoRecord

logger = get_logger("api.ask")

router = APIRouter(prefix="/api/repos", tags=["ask"])


class FocusRequest(BaseModel):
    """Ask about the definition at this line (an editor's "explain this")."""

    file: str
    line: int


class AskRequest(BaseModel):
    query: str
    conversation_id: str | None = None
    focus: FocusRequest | None = None
    # Search wider and read twice as much code (about twice the tokens).
    deep: bool = False
    # Answer the conversation's last question again (needs conversation_id; query is ignored).
    regenerate: bool = False

    @field_validator("query")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be empty")
        return value


@router.post("/{repo_id}/ask")
async def ask(
    req: AskRequest,
    repo: RepoRecord = Depends(get_repo),
    state: AppState = Depends(get_state),
) -> EventSourceResponse:
    """Answer a question about a repo, streaming token/citation/grounding/done events."""
    if repo.status != "ready":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Repo {repo.id!r} is not ready (status: {repo.status})",
        )
    conversation = _conversation_for(state, repo, req)
    query = req.query
    retry_from = None
    keep_old = False
    if req.regenerate:
        messages = state.metadata.list_messages(conversation.id)
        if messages:
            retry_from = messages[-1].id
            if messages[-1].role == "assistant":
                keep_old = bool(messages.pop().content)
        if not messages or messages[-1].role != "user":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "There is no question to answer again")
        query = messages[-1].content
        history = _turns(messages[:-1])
    else:
        history = conversation_history(state, conversation.id)
        state.metadata.add_message(conversation.id, "user", query)
    focus = Focus(req.focus.file, req.focus.line) if req.focus else None
    return EventSourceResponse(
        recorded_events(
            state,
            repo,
            conversation.id,
            query,
            history,
            focus,
            deep=req.deep,
            retry_from=retry_from,
            keep_old=keep_old,
        )
    )


def conversation_history(state: AppState, conversation_id: str) -> list[tuple[str, str]]:
    """Earlier answered turns of the conversation as ``(question, answer)``, oldest first."""
    return _turns(state.metadata.list_messages(conversation_id))


def _turns(messages: list[Message]) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    question: str | None = None
    for message in messages:
        if message.role == "user":
            question = message.content
        elif question is not None and message.content and not message.meta.get("error"):
            turns.append((question, message.content))
            question = None
    return turns


def _conversation_for(state: AppState, repo: RepoRecord, req: AskRequest) -> Conversation:
    """The conversation named in the request (it must belong to this repo), or a new one."""
    if req.conversation_id:
        conversation = state.metadata.get_conversation(req.conversation_id)
        if conversation is None or conversation.repo_id != repo.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
        return conversation
    if req.regenerate:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "regenerate needs a conversation_id")
    return start_conversation(state, repo, req.query)


def start_conversation(state: AppState, repo: RepoRecord, question: str) -> Conversation:
    """A new conversation, titled after its first question."""
    title = " ".join(question.split())[:80]
    return state.metadata.create_conversation(str(uuid.uuid4()), repo.id, title)


async def recorded_events(
    state: AppState,
    repo: RepoRecord,
    conversation_id: str,
    query: str,
    history: list[tuple[str, str]],
    focus: Focus | None = None,
    *,
    deep: bool = False,
    retry_from: int | None = None,
    keep_old: bool = False,
) -> AsyncIterator[dict[str, str]]:
    """Stream the answer, then save it with its citations and grounding."""
    yield sse("conversation", {"id": conversation_id})
    started = time.monotonic()
    text: list[str] = []
    meta: dict[str, Any] = {"citations": [], "commit": repo.head_sha}
    if deep:
        meta["deep"] = True
    finished = False
    try:
        async for event in answer_events(
            state,
            repo,
            query,
            history=history,
            focus=focus,
            deep=deep,
            fresh=retry_from is not None,
        ):
            kind, data = event["event"], json.loads(event["data"])
            if kind == "token":
                text.append(data["text"])
            elif kind == "citation":
                meta["citations"].append(data)
            elif kind in ("grounding", "error", "usage", "notice"):
                meta[kind] = data
            elif kind == "status" and "excerpts" in data:
                meta["read"] = {"excerpts": data["excerpts"], "files": data.get("files")}
            elif kind == "done" and data.get("dropped_sentences"):
                meta["dropped"] = data["dropped_sentences"]
            yield event
        finished = True
        meta["seconds"] = round(time.monotonic() - started, 1)
        content = "".join(text).strip()
        if retry_from is not None:
            if keep_old and "error" in meta:
                return
            message = state.metadata.save_retry(conversation_id, retry_from, content, meta)
            if message is None:
                return
        else:
            message = state.metadata.add_message(conversation_id, "assistant", content, meta)
        yield sse("message", {"id": message.id})
    finally:
        # Also runs when the client disconnects mid-answer; mark what was cut short.
        if not finished and not keep_old:
            if "grounding" not in meta and "error" not in meta:
                meta["incomplete"] = True
            content = "".join(text).strip()
            if retry_from is not None:
                state.metadata.save_retry(conversation_id, retry_from, content, meta)
            else:
                state.metadata.add_message(conversation_id, "assistant", content, meta)
