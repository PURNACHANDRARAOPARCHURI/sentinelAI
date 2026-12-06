"""Dev inbox for the no-Docker dev server: stands in for MailHog.

A tiny SMTP sink on :1025 plus a web page on :8025 that lists what was received (OTP SMS and e-mails).
Standard library only, in-memory, bound to 127.0.0.1. Not for production.
"""

from __future__ import annotations

import asyncio
import html
import time
from email import message_from_bytes
from email.header import decode_header, make_header

MESSAGES: list[dict[str, str]] = []  # newest first
MAX_MESSAGES = 200


async def _smtp(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    async def say(line: str) -> None:
        w.write(line.encode() + b"\r\n")
        await w.drain()

    try:
        await say("220 dev-inbox ready")
        while True:
            raw = await r.readline()
            if not raw:
                break
            cmd = raw.decode("utf-8", "replace").strip().upper()
            if cmd.startswith(("EHLO", "HELO")):
                await say("250 dev-inbox")
            elif cmd.startswith("DATA"):
                await say("354 end with <CRLF>.<CRLF>")
                lines: list[bytes] = []
                while True:
                    ln = await r.readline()
                    if not ln or ln in (b".\r\n", b".\n"):
                        break
                    lines.append(ln[1:] if ln.startswith(b"..") else ln)
                _store(b"".join(lines))
                await say("250 stored")
            elif cmd.startswith("QUIT"):
                await say("221 bye")
                break
            else:  # MAIL FROM / RCPT TO / RSET / NOOP
                await say("250 ok")
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        w.close()


def _store(data: bytes) -> None:
    m = message_from_bytes(data)
    body = ""
    for part in m.walk():
        if part.get_content_maintype() == "text":
            raw = part.get_payload(decode=True)
            if isinstance(raw, bytes):
                body = raw.decode(part.get_content_charset() or "utf-8", "replace")
                break
    MESSAGES.insert(
        0,
        {
            "time": time.strftime("%H:%M:%S"),
            "to": str(make_header(decode_header(str(m.get("To", ""))))),
            "subject": str(make_header(decode_header(str(m.get("Subject", ""))))),
            "body": body,
        },
    )
    del MESSAGES[MAX_MESSAGES:]


def _page() -> bytes:
    items = (
        "".join(
            f"<div class=m><div class=h><b>{html.escape(x['subject'])}</b><span>{x['time']}</span></div>"
            f"<div class=t>To: {html.escape(x['to'])}</div><pre>{html.escape(x['body'])}</pre></div>"
            for x in MESSAGES
        )
        or "<p class=e>No messages yet. Request an OTP in the app; it will appear here.</p>"
    )
    return (
        "<!doctype html><html><head><meta charset=utf-8><meta http-equiv=refresh content=3>"
        "<meta name=viewport content='width=device-width,initial-scale=1'><title>Dev inbox</title><style>"
        "body{font-family:system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 16px;"
        "background:#f5f5f4;color:#1c1917}.m{background:#fff;border:1px solid #e7e5e4;border-radius:8px;"
        "padding:12px 16px;margin:12px 0}.h{display:flex;justify-content:space-between;gap:12px}"
        ".h span,.t,.e{color:#78716c;font-size:13px}pre{white-space:pre-wrap;margin:8px 0 0;font-size:15px}"
        "</style></head><body><h2>Dev inbox</h2><p class=e>OTP SMS and e-mails sent by the dev server. "
        f"Refreshes every 3 s.</p>{items}</body></html>"
    ).encode()


async def _http(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while (await r.readline()) not in (b"\r\n", b"\n", b""):
            pass
        body = _page()
        w.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await w.drain()
    except ConnectionError:
        pass
    finally:
        w.close()


async def start(smtp_port: int = 1025, web_port: int = 8025) -> list[asyncio.AbstractServer]:
    return [
        await asyncio.start_server(_smtp, "127.0.0.1", smtp_port),
        await asyncio.start_server(_http, "127.0.0.1", web_port),
    ]
