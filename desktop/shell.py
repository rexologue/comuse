"""The desktop window's own server: the built web page, and the API under /api for that
window only.

The page is the same as with the dev server: it calls /api and holds no token. Here
the window proves itself with a cookie instead: it opens /open?key=<this launch's key>
once, gets the key as an HttpOnly cookie, and /api lets through only requests that
carry it, adding the API token on the way. The key lives in this process (and in a file
in DATA_DIR readable by the user only, for a second launch), so another user of the
computer or a web page in a browser gets nothing from the port. The API itself is the
same app the services run (single_app), called in this process, not over HTTP."""

from __future__ import annotations

import hmac
import json
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Callable

from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send


COOKIE = "comuse_window"


def build(api: ASGIApp, web_dir: Path, key: str, api_token: Callable[[], str]) -> ASGIApp:
    web_dir = web_dir.resolve()

    async def open_window(request: Request):
        if not hmac.compare_digest(request.query_params.get("key", ""), key):
            return PlainTextResponse("comuse открывается из своего окна", status_code=403)

        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE, key, httponly=True, samesite="strict", path="/")

        return response


    async def page(request: Request):
        # A file of the build, or else index.html: the page's own routes (/tasks/…) are
        # the router's, in the browser.
        path = request.path_params["path"]
        file = (web_dir / path).resolve()

        if path and file.is_file() and file.is_relative_to(web_dir):
            return FileResponse(file)

        return FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})


    app = Starlette(routes=[
        Route("/open", open_window),
        Mount("/api", _WindowOnly(api, key, api_token)),
        Route("/{path:path}", page),
    ])

    # A page that rebinds its own domain to 127.0.0.1 gets nothing (as main's Guard).
    return TrustedHostMiddleware(app, allowed_hosts=["127.0.0.1", "localhost"])


class _WindowOnly:
    """The API for requests with the window's cookie, the API token added."""

    def __init__(self, app: ASGIApp, key: str, api_token: Callable[[], str]):

        self.app = app
        self.key = key
        self.api_token = api_token


    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # The API has no websockets; nothing else passes unchecked.
            return

        headers = [(name, value) for name, value in scope["headers"] if name not in (b"authorization", b"cookie")]
        cookies = [value.decode("latin-1") for name, value in scope["headers"] if name == b"cookie"]

        if not any(hmac.compare_digest(_cookie(text), self.key) for text in cookies):
            body = json.dumps({"error": {"code": "WINDOW_UNKNOWN", "message": "Окно не узнано: закройте comuse и откройте заново"}}, ensure_ascii=False).encode()
            await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})
            return

        headers.append((b"authorization", f"Bearer {self.api_token()}".encode()))
        await self.app({**scope, "headers": headers}, receive, send)


def _cookie(text: str) -> str:
    jar = SimpleCookie()

    try:
        jar.load(text)

    except Exception:
        return ""

    return jar[COOKIE].value if COOKIE in jar else ""
