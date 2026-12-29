"""The local server only serves its own web app and the user's own tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from glowfin.api.security import is_safe_clone_url
from glowfin.config import Config, ServerConfig
from glowfin.server import create_app
from tests.e2e.conftest import make_state


def _app(tmp_path: Path, **fields: Any) -> Any:
    config = Config(data_dir=tmp_path / "data", **fields)  # type: ignore[call-arg]
    return create_app(config, state=make_state(tmp_path, "unused"))


def _client(app: Any, base_url: str = "http://localhost:8000") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


async def test_requests_from_the_bundled_app_are_allowed(tmp_path: Path) -> None:
    async with _client(_app(tmp_path)) as client:
        assert (await client.get("/api/repos")).status_code == 200
        same_origin = await client.get(
            "/api/repos",
            headers={"Origin": "http://localhost:8000", "Sec-Fetch-Site": "same-origin"},
        )
        assert same_origin.status_code == 200
        vite_dev = await client.get("/api/repos", headers={"Origin": "http://localhost:5173"})
        assert vite_dev.status_code == 200


async def test_foreign_host_header_is_rejected(tmp_path: Path) -> None:
    # DNS rebinding: an attacker's domain resolving to 127.0.0.1 still sends its own Host.
    async with _client(_app(tmp_path), base_url="http://attacker.example:8000") as client:
        assert (await client.get("/api/repos")).status_code == 400


async def test_host_names_that_only_look_like_loopback_are_rejected(tmp_path: Path) -> None:
    async with _client(_app(tmp_path), base_url="http://127.attacker.example:8000") as client:
        assert (await client.get("/api/repos")).status_code == 400
    async with _client(_app(tmp_path), base_url="http://127.0.0.2:8000") as client:
        assert (await client.get("/api/repos")).status_code == 200


async def test_malformed_token_is_a_401_not_a_crash(tmp_path: Path) -> None:
    app = _app(tmp_path, api_token=SecretStr("s3cret"))
    async with _client(app) as client:
        bad = "Bearer s3crét".encode()  # raw bytes: httpx refuses non-ASCII header strings
        resp = await client.get("/api/repos", headers={"Authorization": bad})
        assert resp.status_code == 401


async def test_cross_site_api_requests_are_rejected(tmp_path: Path) -> None:
    async with _client(_app(tmp_path)) as client:
        forged = await client.post(
            "/api/repos",
            json={"path": str(tmp_path)},
            headers={"Origin": "https://evil.example"},
        )
        assert forged.status_code == 403
        image_tag = await client.get("/api/repos", headers={"Sec-Fetch-Site": "cross-site"})
        assert image_tag.status_code == 403


async def test_no_wildcard_cors(tmp_path: Path) -> None:
    async with _client(_app(tmp_path)) as client:
        response = await client.get("/api/repos")
        assert "access-control-allow-origin" not in response.headers


async def test_configured_origin_gets_cors(tmp_path: Path) -> None:
    app = _app(tmp_path, server=ServerConfig(allowed_origins=["https://ui.example"]))
    async with _client(app) as client:
        response = await client.get("/api/repos", headers={"Origin": "https://ui.example"})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "https://ui.example"


async def test_api_token_is_enforced_when_configured(tmp_path: Path) -> None:
    app = _app(tmp_path, api_token=SecretStr("s3cret"))
    # With a token, a LAN address works without listing it in allowed_hosts.
    async with _client(app, base_url="http://192.168.1.20:8000") as client:
        assert (await client.get("/api/repos")).status_code == 401
        wrong = await client.get("/api/repos", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401
        bearer = await client.get("/api/repos", headers={"Authorization": "Bearer s3cret"})
        assert bearer.status_code == 200

        login = await client.get("/?token=s3cret")
        assert login.status_code == 303
        assert login.headers["location"] == "/"
        assert "glowfin_token=s3cret" in login.headers["set-cookie"]
        assert "httponly" in login.headers["set-cookie"].lower()
        assert (await client.get("/api/repos")).status_code == 200  # cookie from the login


async def test_the_web_app_signs_in_with_the_token_in_the_body(tmp_path: Path) -> None:
    app = _app(tmp_path, api_token=SecretStr("s3cret"))
    async with _client(app) as client:
        wrong = await client.post("/api/session", json={"token": "nope"})
        assert wrong.status_code == 401 and "set-cookie" not in wrong.headers
        assert (await client.post("/api/session", content=b"not json")).status_code == 401
        signed_in = await client.post("/api/session", json={"token": "s3cret"})
        assert signed_in.status_code == 204
        cookie = signed_in.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "max-age=" in cookie
        assert "secure" not in cookie  # plain HTTP: a Secure cookie would never come back
        assert (await client.get("/api/repos")).status_code == 200
        # A page on another site can't use it to try tokens.
        foreign = await client.post(
            "/api/session", json={"token": "s3cret"}, headers={"Origin": "https://evil.test"}
        )
        assert foreign.status_code == 403


async def test_the_token_cookie_is_secure_over_https(tmp_path: Path) -> None:
    app = _app(tmp_path, api_token=SecretStr("s3cret"))
    async with _client(app, base_url="https://localhost") as client:
        signed_in = await client.post("/api/session", json={"token": "s3cret"})
        assert "secure" in signed_in.headers["set-cookie"].lower()


async def test_base64_tokens_work_with_cookie_and_query_login(tmp_path: Path) -> None:
    token = "3q2+7w/="
    app = _app(tmp_path, api_token=SecretStr(token))
    async with _client(app) as client:
        signed_in = await client.post("/api/session", json={"token": token})
        assert signed_in.status_code == 204
        assert (await client.get("/api/repos")).status_code == 200
    async with _client(app) as client:
        login = await client.get(f"/?token={token}&view=home")
        assert login.status_code == 303
        assert login.headers["location"] == "/?view=home"
        assert (await client.get("/api/repos")).status_code == 200
    async with _client(app) as client:
        login = await client.get("/?token=3q2%2B7w%2F%3D")
        assert login.status_code == 303
        assert login.headers["location"] == "/"
        assert (await client.get("/api/repos")).status_code == 200
    async with _client(app) as client:
        bearer = await client.get("/api/repos", headers={"Authorization": f"Bearer {token}"})
        assert bearer.status_code == 200


async def test_unparseable_sibling_cookie_does_not_drop_token_cookie(tmp_path: Path) -> None:
    token = "3q2+7w/="
    app = _app(tmp_path, api_token=SecretStr(token))
    async with _client(app) as client:
        ok = await client.get(
            "/api/repos",
            headers={"Cookie": f'prefs={{"mode":"dark"}}; glowfin_token="{token}"'},
        )
        assert ok.status_code == 200
        bad = await client.get(
            "/api/repos",
            headers={"Cookie": 'prefs={"mode":"dark"}; glowfin_token="wrong"'},
        )
        assert bad.status_code == 401


async def test_blank_token_means_no_token(tmp_path: Path) -> None:
    app = _app(tmp_path, api_token=SecretStr("  "))
    async with _client(app) as client:
        assert (await client.get("/api/repos")).status_code == 200


async def test_unsafe_clone_urls_are_refused_before_git_runs(tmp_path: Path) -> None:
    async with _client(_app(tmp_path)) as client:
        for url in ("file:///etc", "ext::sh -c 'touch /tmp/x'", "--upload-pack=touch /tmp/x"):
            response = await client.post("/api/repos", json={"url": url})
            assert response.status_code == 400, url


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://github.com/glowfin-dev/glowfin.git", True),
        ("https://git.example.com:8443/group/sub/repo", True),
        ("git@github.com:owner/repo.git", True),
        ("ssh://git@github.com/owner/repo.git", True),
        ("http://github.com/owner/repo", False),
        ("https://user:pass@github.com/owner/repo", False),
        ("https://github.com/owner/../../etc", False),
        ("file:///etc/passwd", False),
        ("ext::sh -c touch", False),
        ("-uhttps://github.com/owner/repo", False),
    ],
)
def test_clone_url_allowlist(url: str, allowed: bool) -> None:
    assert is_safe_clone_url(url) is allowed
