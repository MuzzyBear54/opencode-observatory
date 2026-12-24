"""Dependency-free HTTP server exposing the JSON API and the static dashboard.

Design notes:

* ``http.server.ThreadingHTTPServer`` with one read-only index connection per
  request.  SQLite connections are not shared across threads, and the dataset
  is small enough that re-opening per request keeps the implementation simple
  and safe.
* No network access is performed by the server itself; it binds to localhost by
  default and serves only files inside ``web/``.
* Unknown API routes and unknown session ids return a JSON 404, never HTML.
* Static serving resolves real paths and refuses to escape the web directory.
* Requests must name this machine in their ``Host`` header.  A website can point
  its own domain at 127.0.0.1 (DNS rebinding) and would otherwise be able to read
  the API through the visitor's browser.
"""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import posixpath
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .analytics import Analytics, AnalyticsError, UnknownRangeError
from .config import Settings
from .costs import load_pricing_lenient
from .premium_ledger import LedgerError, context_summary, read_events, routing_summary
from .store import Store, StoreError, StoreNotFound

__all__ = ["ObservatoryApp", "ObservatoryRequestHandler", "make_server", "run_server"]

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}


def host_allowed(header: Optional[str], configured: str = "") -> bool:
    """Is this ``Host`` header one that only this server can be reached by?

    Accepted are IP addresses, ``localhost`` and the host name the server was
    started with.  Any other name may belong to a website that points its domain
    here.  Browsers always send the header; tools that omit it are not at risk.
    """
    if header is None:
        return True
    name = header.strip().lower()
    if name.startswith("["):
        name = name[1:].partition("]")[0]
    else:
        name = name.partition(":")[0]
    name = name.rstrip(".")
    if name in ("localhost", configured.strip().lower().rstrip(".")) and name:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class ObservatoryApp:
    """Application state shared by all request handlers."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        pricing_path: Optional[os.PathLike] = None,
        web_dir: Optional[os.PathLike] = None,
        verbose: bool = False,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.pricing_path = Path(pricing_path).expanduser() if pricing_path else self.settings.pricing_path
        self.web_dir = Path(web_dir).expanduser() if web_dir else self.settings.web_dir
        self.verbose = verbose

    def analytics(self) -> Analytics:
        """Open the index read-only and return an analytics handle."""
        store = Store.open_readonly(self.settings.store_path)
        try:
            pricing = load_pricing_lenient(self.pricing_path)
            return Analytics(store, pricing=pricing, settings=self.settings)
        except Exception:
            store.close()
            raise

    def api_meta(self) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.meta())

    def api_overview(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.overview(params.get("range", "all")))

    def api_models(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.models(params.get("range", "all")))

    def api_agents(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.agents(params.get("range", "all")))

    def api_projects(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.projects(params.get("range", "all")))

    def api_usage(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.usage(params.get("range", "all")))

    def api_google(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.google(params.get("range", "all")))

    def api_trends(self, params: Dict[str, str]) -> Dict[str, Any]:
        bucket = params.get("bucket", "day")
        return self._read(
            lambda analytics: analytics.trends(params.get("range", "all"), bucket)
        )

    def api_delegation(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.delegation(params.get("range", "all")))

    def api_pricing(self, params: Dict[str, str]) -> Dict[str, Any]:
        return self._read(
            lambda analytics: analytics.pricing_report(params.get("range", "all"))
        )

    def api_config(self) -> Dict[str, Any]:
        return self._read(lambda analytics: analytics.config())

    def _ledger_events(self) -> list:
        return read_events(self.settings.events_path)["events"]

    def api_routing(self, params: Dict[str, str]) -> Dict[str, Any]:
        return routing_summary(self._ledger_events(), params.get("range", "all"))

    def api_context(self, params: Dict[str, str]) -> Dict[str, Any]:
        return context_summary(self._ledger_events(), params.get("range", "all"))

    def api_sessions(self, params: Dict[str, str]) -> Dict[str, Any]:
        limit = _int_param(params, "limit", 50)
        offset = _int_param(params, "offset", 0)
        return self._read(
            lambda analytics: analytics.sessions_list(
                range_spec=params.get("range", "all"),
                project=params.get("project") or None,
                agent=params.get("agent") or None,
                model=params.get("model") or None,
                q=params.get("q") or None,
                limit=limit,
                offset=offset,
                sort=params.get("sort", "recent"),
            )
        )

    def api_session(self, session_id: str, params: Dict[str, str]) -> Optional[Dict[str, Any]]:
        return self._read(
            lambda analytics: analytics.session_detail(
                session_id, params.get("range", "all")
            )
        )

    def _read(self, action: Callable[[Analytics], Any]) -> Any:
        analytics = self.analytics()
        try:
            return action(analytics)
        finally:
            analytics.close()


def _int_param(params: Dict[str, str], name: str, default: int) -> int:
    raw = params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError("parameter %r must be an integer" % (name,))


class ObservatoryRequestHandler(BaseHTTPRequestHandler):
    """Routes ``/api/*`` to analytics and everything else to static files."""

    server_version = "OpenCodeObservatory/%s" % (__version__,)
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ plumbing
    @property
    def app(self) -> ObservatoryApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib name
        if getattr(self.server, "verbose", False):  # type: ignore[attr-defined]
            sys.stderr.write(
                "%s - %s\n" % (self.address_string(), fmt % args)
            )

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib name
        self._handle(write_body=False)

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        self._handle(write_body=True)

    def _handle(self, write_body: bool = True) -> None:
        if not host_allowed(self.headers.get("Host"), getattr(self.server, "configured_host", "")):
            self._send_text("unknown host name\n", write_body, HTTPStatus.MISDIRECTED_REQUEST)
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path or "/")
        params = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        if path == "/api" or path.startswith("/api/"):
            self._handle_api(path, params, write_body)
        else:
            self._handle_static(path, write_body)

    # ----------------------------------------------------------------------- API
    def _handle_api(self, path: str, params: Dict[str, str], write_body: bool) -> None:
        app = self.app
        try:
            if path in ("/api", "/api/"):
                self._send_json(
                    {
                        "application": "opencode-observatory",
                        "version": __version__,
                        "endpoints": sorted(_API_ROUTES) + ["/api/sessions/<id>"],
                    },
                    write_body,
                )
                return
            if path.startswith("/api/sessions/"):
                session_id = path[len("/api/sessions/") :].strip("/")
                if not session_id or "/" in session_id:
                    self._send_json(
                        {"error": "not_found", "detail": "unknown API route"}, write_body, HTTPStatus.NOT_FOUND
                    )
                    return
                detail = app.api_session(session_id, params)
                if detail is None:
                    self._send_json(
                        {
                            "error": "session_not_found",
                            "detail": "no session with id %r in the observatory index" % (session_id,),
                        },
                        write_body,
                        HTTPStatus.NOT_FOUND,
                    )
                    return
                self._send_json(detail, write_body)
                return
            handler = _API_ROUTES.get(path)
            if handler is None:
                self._send_json(
                    {"error": "not_found", "detail": "unknown API route %s" % (path,)},
                    write_body,
                    HTTPStatus.NOT_FOUND,
                )
                return
            if handler == "api_meta" or handler == "api_config":
                payload = getattr(app, handler)()
            else:
                payload = getattr(app, handler)(params)
            self._send_json(payload, write_body)
        except UnknownRangeError as exc:
            self._send_json(
                {"error": "invalid_range", "detail": str(exc)}, write_body, HTTPStatus.BAD_REQUEST
            )
        except AnalyticsError as exc:
            self._send_json(
                {"error": "analytics_error", "detail": str(exc)}, write_body, HTTPStatus.BAD_REQUEST
            )
        except ValueError as exc:
            self._send_json(
                {"error": "invalid_request", "detail": str(exc)}, write_body, HTTPStatus.BAD_REQUEST
            )
        except LedgerError as exc:
            self._send_json(
                {"error": "ledger_error", "detail": str(exc)},
                write_body,
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        except StoreNotFound as exc:
            self._send_json(
                {
                    "error": "index_not_found",
                    "detail": str(exc),
                    "hint": "python -m opencode_observatory ingest",
                },
                write_body,
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        except StoreError as exc:
            self._send_json(
                {"error": "store_error", "detail": str(exc)}, write_body, HTTPStatus.SERVICE_UNAVAILABLE
            )
        except Exception as exc:  # noqa: BLE001 - never leak a traceback to clients
            if getattr(self.server, "verbose", False):  # type: ignore[attr-defined]
                traceback.print_exc()
            self._send_json(
                {"error": "internal_error", "detail": str(exc)}, write_body, HTTPStatus.INTERNAL_SERVER_ERROR
            )

    def _send_json(
        self,
        payload: Any,
        write_body: bool = True,
        status: HTTPStatus = HTTPStatus.OK,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        if write_body:
            self.wfile.write(body)

    # -------------------------------------------------------------------- static
    def _handle_static(self, path: str, write_body: bool) -> None:
        web_root = Path(self.app.web_dir).resolve()
        if not web_root.is_dir():
            self._send_text(
                "web assets not found at %s\n" % (web_root,),
                write_body,
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )
            return
        segments = [segment for segment in path.split("/") if segment not in ("", ".")]
        if any(segment == ".." for segment in segments):
            self._send_text("forbidden\n", write_body, HTTPStatus.FORBIDDEN)
            return
        relative = posixpath.normpath(path).lstrip("/")
        if relative in ("", "."):
            relative = "index.html"
        candidate = (web_root / relative).resolve()
        try:
            candidate.relative_to(web_root)
        except ValueError:
            self._send_text("forbidden\n", write_body, HTTPStatus.FORBIDDEN)
            return
        if not candidate.is_file():
            if not os.path.splitext(relative)[1]:
                candidate = web_root / "index.html"
            else:
                self._send_text("not found\n", write_body, HTTPStatus.NOT_FOUND)
                return
            if not candidate.is_file():
                self._send_text("not found\n", write_body, HTTPStatus.NOT_FOUND)
                return
        try:
            body = candidate.read_bytes()
        except OSError:
            self._send_text("not found\n", write_body, HTTPStatus.NOT_FOUND)
            return
        suffix = candidate.suffix.lower()
        content_type = _CONTENT_TYPES.get(suffix) or mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Local tool: revalidate every asset so a rebuilt dashboard is not stale.
        self.send_header("Cache-Control", "no-cache")
        self._security_headers()
        self.end_headers()
        if write_body:
            self.wfile.write(body)

    def _send_text(self, text: str, write_body: bool, status: HTTPStatus) -> None:
        body = text.encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        if write_body:
            self.wfile.write(body)

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'",
        )


_API_ROUTES = {
    "/api/meta": "api_meta",
    "/api/overview": "api_overview",
    "/api/models": "api_models",
    "/api/agents": "api_agents",
    "/api/sessions": "api_sessions",
    "/api/projects": "api_projects",
    "/api/usage": "api_usage",
    "/api/google": "api_google",
    "/api/trends": "api_trends",
    "/api/delegation": "api_delegation",
    "/api/pricing": "api_pricing",
    "/api/config": "api_config",
    "/api/routing": "api_routing",
    "/api/context": "api_context",
}


class ObservatoryHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        app: ObservatoryApp,
        handler_class: type = ObservatoryRequestHandler,
    ) -> None:
        self.app = app
        self.verbose = app.verbose
        self.configured_host = str(server_address[0])
        super().__init__(server_address, handler_class)


def make_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    settings: Optional[Settings] = None,
    pricing_path: Optional[os.PathLike] = None,
    web_dir: Optional[os.PathLike] = None,
    verbose: bool = False,
) -> ObservatoryHTTPServer:
    """Create (but do not start) an HTTP server.  ``port=0`` picks a free port."""
    app = ObservatoryApp(
        settings=settings, pricing_path=pricing_path, web_dir=web_dir, verbose=verbose
    )
    return ObservatoryHTTPServer((host, int(port)), app)


def run_server(server: ObservatoryHTTPServer, quiet: bool = False) -> None:
    """Serve until interrupted."""
    host, port = server.server_address[0], server.server_address[1]
    if not quiet:
        print("OpenCode Observatory listening on http://%s:%d" % (host, port))
        print("Serving dashboard from %s" % (server.app.web_dir,))
        print("Index: %s" % (server.app.settings.store_path,))
        print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if not quiet:
            print("\nStopping.")
    finally:
        server.server_close()
