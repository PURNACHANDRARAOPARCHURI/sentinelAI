"""Public demo: serve the React build and the API from ONE port (used by the Hugging Face Space).

Same routing as infra/caddy/Caddyfile, without Caddy:
  /api/*                     -> API with the /api prefix stripped (SSE streams pass straight through)
  /docs, /redoc, /openapi.json -> API docs
  /demo-inbox                -> OTP SMS / e-mails captured by the dev inbox (recipients masked)
  anything else              -> frontend file if it exists, otherwise index.html (client-side routing)

Started by app.scripts.dev_server when FRONTEND_DIR is set. Not for production.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from starlette.responses import FileResponse, HTMLResponse
from starlette.staticfiles import StaticFiles

_API_PREFIX = "/api"
_API_DIRECT = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
_EMAIL = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+)")
_PHONE = re.compile(r"\+?\d[\d\s-]{6,}(\d{2})")


def _mask(text: str) -> str:
    return _PHONE.sub(r"••••••\1", _EMAIL.sub(r"\1•••\2", text))


def inbox_page() -> bytes:
    from app.scripts import dev_inbox

    items = (
        "".join(
            f"<div class=m><div class=h><b>{html.escape(x['subject'])}</b><span>{x['time']}</span></div>"
            f"<div class=t>To: {html.escape(_mask(x['to']))}</div><pre>{html.escape(x['body'])}</pre></div>"
            for x in dev_inbox.MESSAGES[:30]
        )
        or "<p class=e>No messages yet. Request an OTP in the app; it will appear here.</p>"
    )
    return (
        "<!doctype html><html><head><meta charset=utf-8><meta http-equiv=refresh content=3>"
        "<meta name=viewport content='width=device-width,initial-scale=1'><title>SentinelAI demo inbox</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 16px;"
        "background:#f5f5f4;color:#1c1917}.m{background:#fff;border:1px solid #e7e5e4;border-radius:8px;"
        "padding:12px 16px;margin:12px 0}.h{display:flex;justify-content:space-between;gap:12px}"
        ".h span,.t,.e{color:#78716c;font-size:13px}pre{white-space:pre-wrap;margin:8px 0 0;font-size:15px}"
        "</style></head><body><h2>SentinelAI demo inbox</h2><p class=e>This public demo sends no real SMS or "
        "e-mail. One-time passwords appear here instead, visible to every visitor, so never enter real "
        f"contact details. Refreshes every 3 s. <a href='/'>Back to the app</a></p>{items}</body></html>"
    ).encode()


class DemoSite:
    """Pure ASGI router; lifespan events go to the API so its startup and shutdown still run."""

    def __init__(self, api: Any, frontend_dir: str | Path) -> None:
        self.api = api
        self.root = Path(frontend_dir).resolve()
        self.index = self.root / "index.html"
        if not self.index.is_file():
            raise FileNotFoundError(f"no index.html in {self.root} - build the frontend first")
        self.static = StaticFiles(directory=self.root)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.api(scope, receive, send)
            return
        path: str = scope.get("path", "/")
        if path == _API_PREFIX or path.startswith(_API_PREFIX + "/"):
            inner = path[len(_API_PREFIX) :] or "/"
            scope = {**scope, "path": inner, "raw_path": inner.encode()}
            await self.api(scope, receive, send)
            return
        if path in _API_DIRECT:
            await self.api(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        if path == "/demo-inbox":
            await HTMLResponse(inbox_page(), headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        target = (self.root / path.lstrip("/")).resolve()
        if path != "/" and target.is_file() and self.root in target.parents:
            await self.static(scope, receive, send)
            return
        await FileResponse(self.index, headers={"Cache-Control": "no-cache"})(scope, receive, send)


def with_frontend(api: Any, frontend_dir: str | Path) -> DemoSite:
    return DemoSite(api, frontend_dir)
