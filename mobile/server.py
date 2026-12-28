#!/usr/bin/env python3
"""Loopback-only mobile mirror for mono-flow.

Serves one responsive page and a small JSON API over the same SQLite store as
the Desktop plugin. It binds to loopback only; a TLS-terminating reverse proxy
in front of it (for example Tailscale Serve) is the only ingress.

    MONO_FLOW_DB=/tmp/test.db python3 mobile/server.py --port 9122

Auth is a bearer token stored at ``<flow dir>/mobile_token`` (0600). The first
request may carry it as ``?t=``; the server then sets an HttpOnly cookie and
redirects so the token leaves the address bar.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import sys
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

def _default_lib() -> Path:
    """Where ``mono_flow_core.py`` lives: this checkout, then the installed copies."""
    home = Path.home()
    candidates: list[Path] = [
        Path(__file__).resolve().parents[1] / "lib",
        home / ".hermes" / "mono-flow" / "lib",
        home / ".hermes" / "plugins" / "mono-flow" / "lib",
        *sorted(home.glob(".hermes/profiles/*/plugins/mono-flow/lib")),
    ]
    for candidate in candidates:
        if (candidate / "mono_flow_core.py").is_file():
            return candidate
    return home / ".hermes" / "mono-flow" / "lib"


LIB = Path(os.environ.get("MONO_FLOW_LIB") or _default_lib())
sys.path.insert(0, str(LIB))

import mono_flow_core as core  # noqa: E402

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import push  # noqa: E402

COOKIE = "mono_flow_mobile"


def _https_host_suffixes() -> tuple[str, ...]:
    """Extra host suffixes that mean "arrived over TLS", read per request.

    Comma-separated in MONO_FLOW_HTTPS_HOST_SUFFIXES (for example a private
    tunnel domain). Empty by default.
    """
    return tuple(
        suffix.strip().lower().lstrip(".")
        for suffix in os.environ.get("MONO_FLOW_HTTPS_HOST_SUFFIXES", "").split(",")
        if suffix.strip()
    )

LOGIN_HTML = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Mono-flow</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #0b0f14; color: #e6edf3;
    font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }
  main { width: min(100% - 32px, 360px); padding: 8px 0 32px; }
  .kicker {
    margin: 0 0 10px; color: #6aa89f; font-size: 11px; font-weight: 800;
    letter-spacing: .14em;
  }
  h1 { margin: 0 0 10px; font-size: 28px; letter-spacing: -.03em; }
  p { margin: 0 0 22px; color: #93a4b8; font-size: 14px; }
  code {
    color: #c8d5e3; background: #151b23; border: 1px solid #26303b;
    border-radius: 5px; padding: 1px 5px; font-size: 13px;
  }
  label { display: block; margin: 0 0 6px; color: #93a4b8; font-size: 12px; font-weight: 700; }
  input {
    width: 100%; margin: 0 0 12px; padding: 12px;
    border: 1px solid #26303b; border-radius: 11px;
    background: #111720; color: #e6edf3; font: inherit; font-size: 16px;
  }
  input:focus { outline: 2px solid #4f8f86; outline-offset: 1px; }
  button {
    width: 100%; padding: 12px; border: 1px solid #4f8f86; border-radius: 11px;
    background: #4f8f86; color: #07100f; font: inherit; font-weight: 800;
  }
  button:active { transform: scale(.99); }
</style>
<main>
  <p class="kicker">MONO-FLOW</p>
  <h1>Open the flow</h1>
  <p>Paste the key from the email. It is in the link after <code>?t=</code>.</p>
  <form method="post" action="/login">
    <label for="t">Key</label>
    <input id="t" name="t" type="password" autocomplete="off" autocapitalize="off"
           autocorrect="off" spellcheck="false" placeholder="Key" required>
    <button type="submit">Open</button>
  </form>
</main>
</html>
"""
MAX_BODY = 64 * 1024
STATIC = {
    "/icon.svg": ("image/svg+xml", "icon.svg"),
    "/icon-180.png": ("image/png", "icon-180.png"),
    "/icon-192.png": ("image/png", "icon-192.png"),
    "/icon-512.png": ("image/png", "icon-512.png"),
    "/icon-32.png": ("image/png", "icon-32.png"),
    "/favicon.ico": ("image/png", "icon-32.png"),
}


def token_path() -> Path:
    return core.db_path().parent / "mobile_token"


def ensure_token() -> str:
    path = token_path()
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    value = secrets.token_urlsafe(32)
    path.write_text(value + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return value


def valid_token(candidate: str) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate, ensure_token())


def cookie_token(header: str) -> str:
    if not header:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(header)
    except Exception:
        return ""
    morsel = jar.get(COOKIE)
    return morsel.value if morsel else ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mono-flow-mobile/1.0"

    # ---- responses -----------------------------------------------------
    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _html(self, status: int, text: str, extra: dict[str, str] | None = None) -> None:
        self._send(status, text.encode("utf-8"), "text/html; charset=utf-8", extra)

    def _error(self, status: int, detail: str) -> None:
        self._json(status, {"detail": detail})

    # ---- auth ----------------------------------------------------------
    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        host = (self.headers.get("Host") or "").split(":", 1)[0].strip().lower().rstrip(".")
        if proto == "https":
            return True
        return any(host.endswith("." + suffix) or host == suffix for suffix in _https_host_suffixes())

    def _cookie_header(self, token: str) -> str:
        parts = [f"{COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Lax", "Max-Age=31536000"]
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization") or ""
        if header.lower().startswith("bearer "):
            return valid_token(header[7:].strip())
        return valid_token(cookie_token(self.headers.get("Cookie") or ""))

    # ---- routing -------------------------------------------------------
    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/health":
            self._json(200, {"ok": True, "service": "mono-flow-mobile"})
            return

        if path == "/manifest.json":
            manifest = {
                "name": "Mono-flow",
                "short_name": "Mono-flow",
                "id": "/",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#0b0f14",
                "theme_color": "#0b0f14",
                "icons": [
                    {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {
                        "src": "/icon-512.png",
                        "sizes": "512x512",
                        "type": "image/png",
                        "purpose": "any maskable",
                    },
                ],
            }
            self._json(200, manifest)
            return

        if path == "/sw.js":
            self._send(
                200,
                (HERE / "sw.js").read_bytes(),
                "application/javascript; charset=utf-8",
                {"Service-Worker-Allowed": "/"},
            )
            return

        if path == "/api/push/public-key":
            if not self._authorized():
                self._error(401, "not authorized")
                return
            vapid = push.ensure_vapid(core.db_path().parent)
            if not vapid:
                self._error(503, "push is not available on the server")
                return
            self._json(200, {"key": vapid["public_key"]})
            return

        if path == "/api/push/status":
            if not self._authorized():
                self._error(401, "not authorized")
                return
            root = core.db_path().parent
            self._json(
                200,
                {
                    "available": push.available(root),
                    "subscriptions": len(push.load_subscriptions(root)),
                },
            )
            return

        if path in STATIC:
            content_type, filename = STATIC[path]
            self._send(200, (HERE / filename).read_bytes(), content_type)
            return

        if path == "/" or path.startswith("/card/"):
            supplied = (parse_qs(parsed.query).get("t") or [""])[0]
            target = parsed.path if path.startswith("/card/") else "/"
            if valid_token(supplied):
                self.send_response(HTTPStatus.SEE_OTHER)
                self.send_header("Location", target)
                self.send_header("Set-Cookie", self._cookie_header(ensure_token()))
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            if not self._authorized():
                self._html(401, LOGIN_HTML)
                return
            self._html(200, (HERE / "index.html").read_text(encoding="utf-8"))
            return

        if path == "/api/flow":
            if not self._authorized():
                self._error(401, "not authorized")
                return
            try:
                self._json(200, core.flow(answered_limit=50))
            except Exception as exc:  # noqa: BLE001
                self._error(500, f"store: {exc}")
            return

        self._error(404, "not found")

    def _read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._error(400, "invalid body")
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "invalid json")
            return None
        if not isinstance(payload, dict):
            self._error(400, "invalid json")
            return None
        return payload

    def _handle_login(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._error(400, "invalid body")
            return
        raw = self.rfile.read(length).decode("utf-8", "replace")
        supplied = ""
        content_type = self.headers.get("Content-Type") or ""
        if "application/json" in content_type:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                supplied = str(payload.get("t") or payload.get("token") or "")
        else:
            supplied = (parse_qs(raw).get("t") or [""])[0]
        if not valid_token(supplied):
            self._html(401, LOGIN_HTML)
            return
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", self._cookie_header(ensure_token()))
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/login":
            self._handle_login()
            return
        if path not in {"/api/answer", "/api/notices/read", "/api/push/subscribe", "/api/push/unsubscribe"}:
            self._error(404, "not found")
            return
        if not self._authorized():
            self._error(401, "not authorized")
            return
        payload = self._read_json()
        if payload is None:
            return

        if path == "/api/notices/read":
            try:
                marked = core.mark_notice_read(
                    str(payload.get("id") or ""), all_notices=bool(payload.get("all"))
                )
            except core.ValidationError as exc:
                self._error(400, str(exc))
                return
            self._json(200, {"ok": True, "marked_read": marked})
            return

        if path == "/api/push/subscribe":
            subscription = payload.get("subscription") if "subscription" in payload else payload
            try:
                count = push.add_subscription(core.db_path().parent, subscription)
            except ValueError as exc:
                self._error(400, str(exc))
                return
            self._json(200, {"ok": True, "subscriptions": count})
            return

        if path == "/api/push/unsubscribe":
            endpoint = str(payload.get("endpoint") or "").strip()
            if not endpoint:
                self._error(400, "endpoint is required")
                return
            count = push.remove_subscription(core.db_path().parent, endpoint)
            self._json(200, {"ok": True, "subscriptions": count})
            return

        card_id = str(payload.get("id") or "").strip()
        choice = str(payload.get("choice") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not card_id or (not choice and not text):
            self._error(400, "id and one of choice/text are required")
            return
        try:
            card = core.answer_card(
                card_id,
                choice=choice,
                text=text,
                via="mobile",
                allow_recovery=payload.get("allow_recovery") is True,
            )
        except core.ValidationError as exc:
            self._error(400, str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            self._error(500, f"store: {exc}")
            return
        self._json(200, {"card": card})

    def log_message(self, format: str, *args: Any) -> None:
        line = format % args
        line = re.sub(r"([?&]t=)[^&\s\"]+", r"\1[REDACTED]", line)
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.address_string(), self.log_date_time_string(), line)
        )
        sys.stderr.flush()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _ensure_push_runtime() -> None:
    """Re-exec into the pywebpush venv when the LaunchAgent starts system Python."""
    if os.environ.get("MONO_FLOW_REEXEC") == "1":
        return
    root = core.db_path().parent
    if push.available(root):
        return
    base = Path.home() / ".hermes" / "mono-flow"
    candidates = [base / "venv-314" / "bin" / "python"]
    candidates.extend(sorted(base.glob("venv-*/bin/python")))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            os.environ["MONO_FLOW_REEXEC"] = "1"
            os.execv(
                str(candidate),
                [str(candidate), str(Path(__file__).resolve()), *sys.argv[1:]],
            )


def main() -> int:
    _ensure_push_runtime()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("MONO_FLOW_MOBILE_PORT") or "8943")
    )
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    ensure_token()
    root = core.db_path().parent
    push.ensure_vapid(root)
    push.start_notifier(core.db_path(), root)
    server = Server((args.bind, args.port), Handler)
    print(f"mono-flow mobile on http://{args.bind}:{args.port}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
