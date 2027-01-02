"""End-to-end tests for drift detection through the API (fake models and LLM)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from glowfin.generation.llm.anthropic import AnthropicClient
from glowfin.generation.llm.base import Message
from glowfin.server import create_app
from tests.e2e.conftest import FakeLLM, collect_sse, make_state
from tests.unit.test_llm_clients import _NO_TEMPERATURE, _USAGE, _bad_request, _install_anthropic

# The fake LLM's verdict for the one statement the zero-token checks leave open.
_VERDICTS = json.dumps(
    [{"id": "S1", "verdict": "correct", "evidence": "[C1:4-5]", "reason": "It strips slashes."}]
)

README = """\
# Demo

| Key | Default | Purpose |
|---|---|---|
| `request_timeout` | `30` | Seconds before a request is abandoned. |

Call `handle_routes` to dispatch a request.

The `handle_route` function strips the leading and trailing "/" characters.
"""

CODE = """\
class Settings:
    request_timeout: int = 10

def handle_route(path):
    return path.strip("/")
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


def make_drift_repo(root: Path) -> Path:
    """A committed project whose docs name a function a later commit renamed, and state a
    default the code doesn't set."""
    root.mkdir(parents=True)
    (root / "README.md").write_text(README, encoding="utf-8")
    (root / "router.py").write_text(CODE.replace("handle_route(", "handle_routes("), "utf-8")
    _git(root, "init", "-q", ".")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "First version")
    (root / "router.py").write_text(CODE, encoding="utf-8")
    _git(root, "commit", "-qam", "Rename handle_routes to handle_route")
    return root


def client_for(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


def index_drift_demo(state: object, tmp_path: Path) -> str:
    repo = make_drift_repo(tmp_path / "drifty")
    return state.pipeline.index(repo, name="drifty").repo_id  # type: ignore[attr-defined]


def _by_status(report: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for finding in report["findings"]:
        out.setdefault(finding["status"], []).append(finding)
    return out


async def test_drift_finds_stale_names_wrong_values_and_checks_claims(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        resp = await client.post(f"/api/repos/{repo_id}/drift")
    assert resp.status_code == 200
    report = resp.json()
    found = _by_status(report)

    (value,) = found["contradicted"]
    assert value["kind"] == "value" and value["doc_line"] == 5
    assert (value["code_file"], value["code_start"]) == ("router.py", 2)
    assert "`30`" in value["reason"] and "`10`" in value["reason"]

    (stale,) = found["stale"]
    assert stale["kind"] == "reference" and stale["subject"] == "handle_routes"
    assert stale["suggestion"] == "handle_route"

    (claim,) = found["supported"]
    assert claim["kind"] == "claim" and claim["code_file"] == "router.py"
    assert report["has_contradictions"] is True


async def test_drift_latest_after_run(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        missing = await client.get(f"/api/repos/{repo_id}/drift/latest")
        assert missing.status_code == 404
        await client.post(f"/api/repos/{repo_id}/drift")
        latest = await client.get(f"/api/repos/{repo_id}/drift/latest")
    assert latest.status_code == 200
    assert latest.json()["findings"]


async def test_drift_stream_emits_progress_and_done(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(client, "GET", f"/api/repos/{repo_id}/drift/stream")
    kinds = [e for e, _ in events]
    stages = [d["stage"] for e, d in events if e == "progress"]
    assert {"references", "values", "claims"} <= set(stages)
    assert kinds[-1] == "done"
    assert events[-1][1]["findings"]


async def test_drift_unknown_repo_404(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    async with client_for(create_app(state=state)) as client:
        resp = await client.post("/api/repos/nope/drift")
    assert resp.status_code == 404


async def test_suppressed_finding_stays_suppressed(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        first = (await client.post(f"/api/repos/{repo_id}/drift")).json()
        (stale,) = [f for f in first["findings"] if f["status"] == "stale"]
        resp = await client.post(
            f"/api/repos/{repo_id}/drift/suppress", json={"fingerprint": stale["fingerprint"]}
        )
        assert resp.status_code == 200
        assert resp.json()["counts"]["stale"] == 0
        assert resp.json()["counts"]["suppressed"] == 1
        latest = (await client.get(f"/api/repos/{repo_id}/drift/latest")).json()
        assert latest["counts"]["suppressed"] == 1
        again = (await client.post(f"/api/repos/{repo_id}/drift")).json()
        (still,) = [f for f in again["findings"] if f["fingerprint"] == stale["fingerprint"]]
        assert still["suppressed"] is True
        assert again["has_contradictions"] is True  # the contradicted value is still open
        await client.post(
            f"/api/repos/{repo_id}/drift/suppress",
            json={"fingerprint": stale["fingerprint"], "suppressed": False},
        )
        restored = (await client.get(f"/api/repos/{repo_id}/drift/latest")).json()
    assert restored["counts"]["stale"] == 1 and restored["counts"]["suppressed"] == 0


async def test_suppress_without_report_is_404(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        resp = await client.post(f"/api/repos/{repo_id}/drift/suppress", json={"fingerprint": "x"})
    assert resp.status_code == 404


@pytest.mark.parametrize("value", ["exclude = 5", 'exclude = ["docs/**", 5]'])
async def test_a_wrong_drift_setting_answers_400_and_saves_no_dismissal(
    tmp_path: Path, value: str
) -> None:
    state = make_state(tmp_path, _VERDICTS)
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        report = (await client.post(f"/api/repos/{repo_id}/drift")).json()
        (stale,) = [f for f in report["findings"] if f["status"] == "stale"]
        (tmp_path / "drifty" / ".glowfin.toml").write_text(f"[drift]\n{value}\n", encoding="utf-8")

        resp = await client.post(
            f"/api/repos/{repo_id}/drift/suppress", json={"fingerprint": stale["fingerprint"]}
        )
        # Read before anything is saved: a dismissal the report cannot show is not kept.
        assert state.metadata.drift_suppressions(repo_id) == set()
        latest = (await client.get(f"/api/repos/{repo_id}/drift/latest")).json()

    assert resp.status_code == 400
    assert ".glowfin.toml: [drift] exclude" in resp.json()["detail"]
    assert latest["counts"]["suppressed"] == 0


class _FailingLLM(FakeLLM):
    """An LLM whose every call fails, like a provider at its rate limit."""

    def __init__(self) -> None:
        super().__init__("")

    async def stream(self, messages: list[Message], system: str | None = None):  # type: ignore[override]
        raise RuntimeError("429 Too Many Requests: rate limit reached")
        yield ""


async def test_llm_failure_keeps_the_zero_token_findings(tmp_path: Path) -> None:
    state = make_state(tmp_path, _VERDICTS)
    state.llm_factory = _FailingLLM  # type: ignore[assignment]
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        events = await collect_sse(client, "GET", f"/api/repos/{repo_id}/drift/stream")
    kinds = [e for e, _ in events]
    assert "notice" in kinds and kinds[-1] == "done"
    report = events[-1][1]
    assert sorted(f["status"] for f in report["findings"]) == ["contradicted", "not_found", "stale"]
    (unchecked,) = [f for f in report["findings"] if f["status"] == "not_found"]
    assert "unavailable" in unchecked["reason"] and unchecked["code_file"] is None
    assert "1 statement wasn't checked" in report["notice"]


def _claude_that_refuses_a_temperature() -> AnthropicClient:
    llm = AnthropicClient("sk-ant-test", "claude-sonnet-5-5")
    _install_anthropic(llm, [_VERDICTS], _USAGE, [_bad_request(_NO_TEMPERATURE)])
    return llm


async def test_drift_works_with_a_model_that_refuses_a_temperature(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    state.llm_factory = _claude_that_refuses_a_temperature
    repo_id = index_drift_demo(state, tmp_path)
    async with client_for(create_app(state=state)) as client:
        report = (await client.post(f"/api/repos/{repo_id}/drift")).json()
    assert "notice" not in report, report["notice"]
    assert [f["kind"] for f in _by_status(report)["supported"]] == ["claim"]


async def test_check_works_with_a_model_that_refuses_a_temperature(tmp_path: Path) -> None:
    state = make_state(tmp_path, "unused")
    state.llm_factory = _claude_that_refuses_a_temperature
    repo_id = index_drift_demo(state, tmp_path)
    statement = 'The `handle_route` function strips the leading and trailing "/" characters.'
    async with client_for(create_app(state=state)) as client:
        resp = await client.post(f"/api/repos/{repo_id}/check", json={"text": statement})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "supported"
