"""The desktop window's server (desktop/shell.py): the page for anyone on this computer,
the API only for the window that opened /open with this launch's key."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from desktop import shell


KEY = "launch-key"


async def _echo(request: Request):
    return JSONResponse({"path": "/" + request.path_params["path"], "authorization": request.headers.get("authorization"), "cookie": request.headers.get("cookie")})


API = Starlette(routes=[Route("/{path:path}", _echo, methods=["GET", "POST"])])


@pytest.fixture
def web(tmp_path):
    (tmp_path / "index.html").write_text("<!doctype html>comuse", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (tmp_path.parent / "secret.txt").write_text("not for the page", encoding="utf-8")

    return tmp_path


def _client(web) -> httpx.AsyncClient:
    app = shell.build(API, web, KEY, lambda: "api-token")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:5000")


async def test_the_window_gets_the_api_with_the_token_added(web):
    async with _client(web) as client:
        opened = await client.get(f"/open?key={KEY}")
        assert opened.status_code == 303 and opened.headers["location"] == "/"
        assert "httponly" in opened.headers["set-cookie"].lower() and "samesite=strict" in opened.headers["set-cookie"].lower()

        answer = (await client.get("/api/tasks")).json()

    # The API routes on its own path; it gets the token, and not the window's cookie.
    assert answer == {"path": "/tasks", "authorization": "Bearer api-token", "cookie": None}


@pytest.mark.parametrize("key", ["", "wrong"])
async def test_without_the_key_the_api_is_closed(web, key):
    async with _client(web) as client:
        assert (await client.get(f"/open?key={key}")).status_code == 403

        refused = await client.get("/api/tasks", headers={"Authorization": "Bearer api-token"})

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "WINDOW_UNKNOWN"


async def test_a_cookie_with_another_key_is_refused(web):
    async with _client(web) as client:
        client.cookies.set(shell.COOKIE, "old-launch")

        assert (await client.get("/api/tasks")).status_code == 401


async def test_the_page_and_its_routes(web):
    async with _client(web) as client:
        assert "comuse" in (await client.get("/")).text
        assert (await client.get("/assets/app.js")).text == "console.log(1)"
        # The router's own paths get the page; nothing outside the build is served.
        assert "comuse" in (await client.get("/tasks/task_1")).text
        assert "not for the page" not in (await client.get("/../secret.txt")).text
        assert "not for the page" not in (await client.get("/%2e%2e/secret.txt")).text


async def test_another_host_is_refused(web):
    async with _client(web) as client:
        assert (await client.get("/", headers={"Host": "evil.example"})).status_code == 400
