"""End-to-end tests for the repos + ask endpoints."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from glowfin.api.ask import AskRequest, ask
from glowfin.api.engine import AppState
from glowfin.generation.llm.base import BaseLLMClient, Message
from glowfin.server import create_app
from tests.e2e.conftest import FakeLLM, collect_sse, index_demo, make_state

_GROUNDED = "The handle_route function dispatches to resolve [router.py:1-2]."
_BAD_CITATION = "Routing happens somewhere [router.py:999]."


def client_for(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def test_list_repos_empty(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        resp = await client.get("/api/repos")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_indexed_repo_listed_and_ready(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        resp = await client.get(f"/api/repos/{repo_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert body["num_files"] == 2  # router.py and README.md (docs are indexed too)
    assert body["languages"] == ["python"]


async def test_ask_streams_grounded_answer(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": "how does routing work"}
        )

    kinds = [e for e, _ in events]
    assert "token" in kinds
    assert "citation" in kinds
    assert "grounding" in kinds
    # The saved answer's id follows `done`, so the app can rate it straight away.
    assert kinds[-2:] == ["done", "message"]
    assert isinstance(events[-1][1]["id"], int)

    # The streamed tokens reconstruct the answer.
    text = "".join(d["text"] for e, d in events if e == "token")
    assert "handle_route" in text

    # The citation resolves to the real file/symbol.
    citation = next(d for e, d in events if e == "citation")
    assert citation["file"] == "router.py"
    assert citation["start"] == 1
    assert citation["symbol"] == "handle_route"

    grounding = next(d for e, d in events if e == "grounding")
    assert 0.0 <= grounding["score"] <= 1.0
    assert grounding["verdict"] in {"high", "medium", "low", "none"}


async def test_ask_bad_citation_is_rejected(tmp_path: Path) -> None:
    # The model only ever returns a citation to a non-existent line; after retries the answer
    # must be rejected, not streamed.
    state = make_state(tmp_path, _BAD_CITATION)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": "routing"}
        )

    kinds = [e for e, _ in events]
    assert "token" not in kinds
    error = next(d for e, d in events if e == "error")
    assert error["type"] == "validation_failed"


class _RateLimitError(Exception):
    status_code = 429


class _RateLimitedLLM(BaseLLMClient):
    def __init__(self) -> None:
        super().__init__("fake")

    async def stream(self, messages, system=None):  # type: ignore[no-untyped-def]
        raise _RateLimitError("rate limit reached")
        yield ""  # unreachable; makes this an async generator


async def test_ask_llm_rate_limited_emits_clean_error(tmp_path: Path) -> None:
    # Regression: when the LLM backend errors (e.g. a 429 rate limit), the ask stream must
    # emit a structured error event, not crash the request with a 500 + stack trace.
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)

    state.llm_factory = _RateLimitedLLM
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": "how does routing work"}
        )

    kinds = [e for e, _ in events]
    assert "token" not in kinds
    error = next(d for e, d in events if e == "error")
    assert error["type"] == "rate_limited"


async def test_ask_unknown_repo_404(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    async with client_for(create_app(state=state)) as client:
        resp = await client.post("/api/repos/nope/ask", json={"query": "x"})
    assert resp.status_code == 404


async def test_ask_empty_query_422(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        resp = await client.post(f"/api/repos/{repo_id}/ask", json={"query": "   "})
    assert resp.status_code == 422


class _ScriptedLLM(FakeLLM):
    """Returns scripted answers in order, records each call and reports token usage."""

    def __init__(self, answers: list[str]) -> None:
        super().__init__("unused")
        self.answers = answers
        self.calls: list[list[Message]] = []

    async def stream(self, messages: list[Message], system: str | None = None):  # type: ignore[override]
        self.calls.append(messages)
        yield self.answers[min(len(self.calls) - 1, len(self.answers) - 1)]
        self.record_usage(prompt=900, completion=60, cached=400)


async def _ask(
    tmp_path: Path,
    llm: _ScriptedLLM,
    *,
    merge: bool = True,
    query: str = "how does routing work",
    state: AppState | None = None,
) -> list[tuple[str, dict]]:
    if state is None:
        state = make_state(tmp_path, "unused")
        if not merge:
            state.pipeline.chunker.merge_tokens = 0  # keep each function its own chunk
    state.llm_factory = lambda: llm  # type: ignore[assignment]
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        return await collect_sse(client, "POST", f"/api/repos/{repo_id}/ask", json={"query": query})


def _text(events: list[tuple[str, dict]]) -> str:
    return "".join(d["text"] for e, d in events if e == "token").strip()


async def test_progress_is_reported_before_the_answer(tmp_path: Path) -> None:
    events = await _ask(tmp_path, _ScriptedLLM([_GROUNDED]))
    kinds = [e for e, _ in events]
    assert kinds[:2] == ["conversation", "status"]
    stages = [d["stage"] for e, d in events if e == "status"]
    assert stages[:3] == ["searching", "reading", "drafting"]
    assert kinds.index("status") < kinds.index("token")
    usage = next(d for e, d in events if e == "usage")
    assert (usage["prompt_tokens"], usage["cached_tokens"], usage["calls"]) == (900, 400, 1)


async def test_excerpt_id_citations_become_file_spans(tmp_path: Path) -> None:
    llm = _ScriptedLLM(["The handle_route function dispatches to resolve [C1:1-2]."])
    events = await _ask(tmp_path, llm)
    assert _text(events) == "The handle_route function dispatches to resolve [router.py:1-2]."
    citation = next(d for e, d in events if e == "citation")
    assert (citation["file"], citation["start"], citation["end"]) == ("router.py", 1, 2)


async def test_an_unverifiable_sentence_is_dropped_not_regenerated(tmp_path: Path) -> None:
    llm = _ScriptedLLM(
        ["The handle_route function calls resolve [router.py:1-2]. It also logs every request."]
    )
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 1
    assert _text(events) == "The handle_route function calls resolve [router.py:1-2]."
    assert next(d for e, d in events if e == "done")["dropped_sentences"] == 1


async def test_retries_with_feedback_only_when_nothing_verifies(tmp_path: Path) -> None:
    llm = _ScriptedLLM(["Routing logs every request and retries failures.", _GROUNDED])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 2
    retry = llm.calls[1]
    assert [m["role"] for m in retry] == ["user", "assistant", "user"]
    assert "could be verified" in retry[-1]["content"]
    assert _text(events) == _GROUNDED


async def test_drops_uncited_filler(tmp_path: Path) -> None:
    filler = "Overall this is a robust and elegant design."
    events = await _ask(tmp_path, _ScriptedLLM([f"{_GROUNDED} {filler}"]))
    assert _text(events) == _GROUNDED
    assert not [d for e, d in events if e == "error"]


async def test_not_found_searches_once_more_for_the_names_it_suggests(tmp_path: Path) -> None:
    llm = _ScriptedLLM(["NOT_FOUND_IN_CODEBASE\nLook for: retry_policy, Backoff"])
    events = await _ask(tmp_path, llm)
    messages = [d["message"] for e, d in events if e == "status"]
    assert "Looking for retry_policy, Backoff" in messages
    assert next(d for e, d in events if e == "error")["type"] == "not_found"
    assert len(llm.calls) == 1  # the second search found nothing new, so no second call


async def test_not_found_twice_for_shown_code_is_corrected_once_in_the_conversation(
    tmp_path: Path,
) -> None:
    refusal = "NOT_FOUND_IN_CODEBASE\nLook for: handle_route"
    llm = _ScriptedLLM([refusal, refusal, _GROUNDED])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 3
    correction = llm.calls[2]
    assert [m["role"] for m in correction] == ["user", "assistant", "user"]
    assert correction[1]["content"] == refusal
    assert "`handle_route` is defined in C" in correction[2]["content"]
    assert _text(events) == _GROUNDED


async def test_no_correction_when_it_asks_for_code_the_project_lacks(tmp_path: Path) -> None:
    llm = _ScriptedLLM(["NOT_FOUND_IN_CODEBASE\nLook for: handle_route, GraphQLView"])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 2  # first try and the follow-up search, no correction
    assert next(d for e, d in events if e == "error")["type"] == "not_found"


async def test_the_correction_is_made_once(tmp_path: Path) -> None:
    llm = _ScriptedLLM(["NOT_FOUND_IN_CODEBASE\nLook for: handle_route"])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 3  # first try, the follow-up search, the correction
    assert next(d for e, d in events if e == "error")["type"] == "not_found"


async def test_a_partial_answer_ends_with_what_the_code_read_does_not_show(
    tmp_path: Path,
) -> None:
    note = "Not shown: how a route is cached between requests."
    events = await _ask(tmp_path, _ScriptedLLM([f"{note} {_GROUNDED}"]))
    assert _text(events) == f"{_GROUNDED} {note}"
    checked = next(d for e, d in events if e == "grounding")["sentences"]
    assert len(checked) == 1 and not checked[0]["text"].startswith("Not shown")  # not scored


@pytest.mark.parametrize("stop_reason", ["stop", "length"])
async def test_a_reply_that_is_only_a_note_searches_for_what_it_names(
    tmp_path: Path, stop_reason: str
) -> None:
    llm = _ScriptedLLM(["Not shown: how a retry_policy backs off."])
    llm.stop_reason = stop_reason
    events = await _ask(tmp_path, llm)
    messages = [d["message"] for e, d in events if e == "status"]
    assert "Looking for how a retry_policy backs off" in messages
    assert next(d for e, d in events if e == "error")["type"] == "not_found"
    assert not [d for e, d in events if e == "token"]


async def test_same_question_and_code_is_answered_from_cache(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    llm = _ScriptedLLM([_GROUNDED])
    await _ask(tmp_path, llm, state=state)
    again = await _ask(tmp_path, llm, state=state)
    assert len(llm.calls) == 1
    assert _text(again) == _GROUNDED
    assert next(d for e, d in again if e == "done")["cached"] is True


async def test_follow_up_questions_see_the_earlier_turn(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    llm = _ScriptedLLM([_GROUNDED])
    state.llm_factory = lambda: llm  # type: ignore[assignment]
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        first = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": "how does routing work"}
        )
        conversation_id = next(d["id"] for e, d in first if e == "conversation")
        await collect_sse(
            client,
            "POST",
            f"/api/repos/{repo_id}/ask",
            json={"query": "and what does it return?", "conversation_id": conversation_id},
        )
    prompt = llm.calls[-1][0]["content"]
    assert "Q: how does routing work" in prompt
    assert prompt.rstrip().endswith("Question: and what does it return?")


async def test_daily_budget_stops_further_questions(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    state.config.generation.daily_token_budget = 1000
    state.metadata.record_usage(
        "groq", "m", "ask", {"prompt_tokens": 900, "completion_tokens": 200, "calls": 1}
    )
    llm = _ScriptedLLM([_GROUNDED])
    events = await _ask(tmp_path, llm, state=state)
    assert next(d for e, d in events if e == "error")["type"] == "budget_exhausted"
    assert llm.calls == []


async def test_ask_rejects_citations_to_lines_the_model_never_saw(tmp_path: Path) -> None:
    # Lines 3-4 exist in router.py but sit between the two retrieved functions.
    llm = _ScriptedLLM(["Routing has a gap between functions [router.py:3-4]."])
    events = await _ask(tmp_path, llm, merge=False)
    assert len(llm.calls) == 3  # nothing verifiable: retried with feedback up to max_retries

    assert "token" not in [e for e, _ in events]
    error = next(d for e, d in events if e == "error")
    assert error["type"] == "validation_failed"
    assert "wasn't retrieved" in error["message"]


async def test_cut_off_answer_warns_and_is_not_cached(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    llm = _ScriptedLLM([_GROUNDED + " It also calls resolve [router.py:1] and"])
    llm.stop_reason = "length"
    for _ in range(2):
        events = await _ask(tmp_path, llm, state=state)
        assert _text(events) == _GROUNDED
        notice = next(d["message"] for e, d in events if e == "notice")
        assert "max_answer_tokens" in notice and "reasoning_effort" in notice
        assert not next(d for e, d in events if e == "done")["cached"]
    assert len(llm.calls) == 2


async def test_reasoning_exhausts_budget_without_retry(tmp_path: Path) -> None:
    llm = _ScriptedLLM([""])
    llm.stop_reason = "max_tokens"
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 1
    error = next(d for e, d in events if e == "error")
    assert error["type"] == "token_limit"
    assert "max_answer_tokens" in error["message"] and "reasoning_effort" in error["message"]
    assert not _text(events)


async def test_token_limit_keeps_a_complete_final_sentence(tmp_path: Path) -> None:
    llm = _ScriptedLLM([_GROUNDED])
    llm.stop_reason = "length"
    events = await _ask(tmp_path, llm)
    assert _text(events) == _GROUNDED
    assert any(e == "notice" for e, _ in events)


@pytest.mark.parametrize(
    "answer",
    [
        'The router returns "Route found." [router.py:1-2]',
        "*It calls resolve.* [router.py:1-2]",
        "یہ روٹر درخواست بھیجتا ہے۔ [router.py:1-2]",
    ],
)
async def test_token_limit_keeps_completed_sentences(tmp_path: Path, answer: str) -> None:
    llm = _ScriptedLLM([answer])
    llm.stop_reason = "length"
    events = await _ask(tmp_path, llm)
    assert _text(events) == answer
    assert any(e == "notice" for e, _ in events)


async def test_fallback_and_cutoff_share_one_notice(tmp_path: Path) -> None:
    llm = _ScriptedLLM([_GROUNDED])
    llm.notice = "Using a fallback model."
    llm.stop_reason = "length"
    events = await _ask(tmp_path, llm)
    (notice,) = [d["message"] for e, d in events if e == "notice"]
    assert "fallback model" in notice and "token limit" in notice
    assert llm.notice is None


async def test_ollama_token_limit_omits_unsupported_settings(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    state.config.generation.llm_backend = "ollama"
    for answer, kind in [(_GROUNDED, "notice"), ("", "error")]:
        llm = _ScriptedLLM([answer])
        llm.stop_reason = "length"
        events = await _ask(tmp_path, llm, state=state)
        assert (
            next(d["message"] for e, d in events if e == kind)
            == "The answer was cut off at the token limit."
        )


class LimitedFirstCall(_ScriptedLLM):
    async def stream(self, messages: list[Message], system: str | None = None):
        self.stop_reason = "length" if not self.calls else "stop"
        async for token in super().stream(messages, system):
            yield token


@pytest.mark.parametrize("answer", [_BAD_CITATION, "Routing logs every request."])
async def test_truncated_invalid_citations_retry_with_feedback(tmp_path: Path, answer: str) -> None:
    llm = LimitedFirstCall([answer, _GROUNDED])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 2
    assert "could be verified" in llm.calls[1][-1]["content"]
    assert _text(events) == _GROUNDED
    assert not any(e in {"notice", "error"} for e, _ in events)


async def test_truncated_sentence_after_gap_reports_token_limit(tmp_path: Path) -> None:
    llm = LimitedFirstCall(["Not shown: how a retry_policy backs off. The router also"])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 1
    assert not any(e == "status" and "Looking for" in d["message"] for e, d in events)
    assert next(d for e, d in events if e == "error")["type"] == "token_limit"


async def test_truncated_not_found_still_searches_for_names(tmp_path: Path) -> None:
    llm = LimitedFirstCall(["NOT_FOUND_IN_CODEBASE\nLook for: handle_route", _GROUNDED])
    events = await _ask(tmp_path, llm)
    assert len(llm.calls) == 2
    assert _text(events) == _GROUNDED
    assert not any(e in {"notice", "error"} for e, _ in events)


async def test_fallback_notice_precedes_not_found_error(tmp_path: Path) -> None:
    llm = _ScriptedLLM(["NOT_FOUND_IN_CODEBASE"])
    llm.notice = "Using a smaller model."
    events = await _ask(tmp_path, llm)
    assert [(e, d["message"]) for e, d in events if e in {"notice", "error"}] == [
        ("notice", "Using a smaller model."),
        ("error", "Not found in this codebase."),
    ]


async def test_fallback_notice_survives_failed_retry(tmp_path: Path) -> None:
    class FailedRetry(_ScriptedLLM):
        async def stream(self, messages: list[Message], system: str | None = None):
            if self.calls:
                raise RuntimeError("provider unavailable")
            async for token in super().stream(messages, system):
                yield token

    llm = FailedRetry([_BAD_CITATION])
    llm.notice = "Using a smaller model."
    events = await _ask(tmp_path, llm)
    assert [e for e, _ in events if e in {"notice", "error"}] == ["notice", "error"]
    assert next(d["message"] for e, d in events if e == "notice") == "Using a smaller model."


_QUERY = "how does routing work"
_OLD_ANSWER = "Routing calls resolve with the path [router.py:1-2]."


def _answered_conversation(
    state: AppState, tmp_path: Path, *, earlier: tuple[tuple[str, str], ...] = ()
) -> tuple[str, str]:
    repo_id = index_demo(state, tmp_path)
    conversation = state.metadata.create_conversation("retry", repo_id, _QUERY)
    for question, answer in [*earlier, (_QUERY, _OLD_ANSWER)]:
        state.metadata.add_message(conversation.id, "user", question)
        state.metadata.add_message(conversation.id, "assistant", answer)
    return repo_id, conversation.id


async def _regenerate(
    state: AppState, repo_id: str, conversation_id: str
) -> list[tuple[str, dict]]:
    async with client_for(create_app(state=state)) as client:
        return await collect_sse(
            client,
            "POST",
            f"/api/repos/{repo_id}/ask",
            json={"query": "ignored", "conversation_id": conversation_id, "regenerate": True},
        )


@pytest.mark.parametrize("error_type", ["budget_exhausted", "rate_limited"])
async def test_regenerate_keeps_old_answer_on_error(tmp_path: Path, error_type: str) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id, conversation_id = _answered_conversation(state, tmp_path)
    before = state.metadata.list_messages(conversation_id)
    if error_type == "budget_exhausted":
        state.config.generation.daily_token_budget = 1000
        state.metadata.record_usage(
            "groq", "m", "ask", {"prompt_tokens": 900, "completion_tokens": 200, "calls": 1}
        )
    else:
        state.llm_factory = _RateLimitedLLM

    events = await _regenerate(state, repo_id, conversation_id)

    assert next(d for e, d in events if e == "error")["type"] == error_type
    assert state.metadata.list_messages(conversation_id) == before


async def test_regenerate_replaces_an_empty_error_with_the_latest_error(tmp_path: Path) -> None:
    state = make_state(tmp_path, _BAD_CITATION)
    repo_id = index_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        first = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": _QUERY}
        )
    conversation_id = next(d["id"] for e, d in first if e == "conversation")
    assert next(d for e, d in first if e == "error")["type"] == "validation_failed"

    state.llm_factory = _RateLimitedLLM
    await _regenerate(state, repo_id, conversation_id)

    messages = state.metadata.list_messages(conversation_id)
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[-1].meta["error"]["type"] == "rate_limited"


async def test_regenerate_keeps_old_answer_on_disconnect(tmp_path: Path) -> None:
    state = make_state(
        tmp_path, _GROUNDED + " The resolve function strips slashes [router.py:5-6]."
    )
    repo_id, conversation_id = _answered_conversation(state, tmp_path)
    before = state.metadata.list_messages(conversation_id)
    repo = state.metadata.get_repo(repo_id)
    assert repo is not None
    request = AskRequest(query="ignored", conversation_id=conversation_id, regenerate=True)

    # HTTPX buffers the response. Close the endpoint's stream after its first answer token.
    response = await ask(request, repo, state)
    stream = response.body_iterator
    try:
        async for event in stream:
            if event["event"] == "token":
                break
        else:
            pytest.fail("The retry ended before streaming an answer token")
    finally:
        await stream.aclose()

    assert state.metadata.list_messages(conversation_id) == before


async def test_regenerate_replaces_old_answer_on_success(tmp_path: Path) -> None:
    state = make_state(tmp_path, _GROUNDED)
    repo_id, conversation_id = _answered_conversation(state, tmp_path)

    events = await _regenerate(state, repo_id, conversation_id)

    assert _text(events) == _GROUNDED
    messages = state.metadata.list_messages(conversation_id)
    assert [(m.role, m.content) for m in messages] == [("user", _QUERY), ("assistant", _GROUNDED)]


async def test_regenerate_excludes_old_answer_from_model_history(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    llm = _ScriptedLLM([_GROUNDED])
    state.llm_factory = lambda: llm
    earlier = ("What does resolve return?", "It strips slashes [router.py:5-6].")
    repo_id, conversation_id = _answered_conversation(state, tmp_path, earlier=(earlier,))

    await _regenerate(state, repo_id, conversation_id)

    prompt = llm.calls[0][0]["content"]
    assert f"Q: {earlier[0]}" in prompt
    assert "It strips slashes" in prompt
    assert "Routing calls resolve with the path" not in prompt
    assert prompt.rstrip().endswith(f"Question: {_QUERY}")


async def test_retry_can_cite_a_shown_path_directly(tmp_path: Path) -> None:
    from tests.e2e.conftest import write_demo_repo

    repo = write_demo_repo(tmp_path)
    path = "my [router].py"
    (repo / "router.py").rename(repo / path)
    state = make_state(tmp_path, "unused")
    llm = _ScriptedLLM([_BAD_CITATION, _GROUNDED.replace("router.py", path)])
    state.llm_factory = lambda: llm
    repo_id = state.pipeline.index(repo, name="demo").repo_id
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(
            client, "POST", f"/api/repos/{repo_id}/ask", json={"query": "how does routing work"}
        )
    assert len(llm.calls) == 2
    assert "[my%20%5Brouter%5D.py::1-2]" in _text(events)
    assert next(d["file"] for e, d in events if e == "citation") == path
