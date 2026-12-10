"""Pure-stdlib localhost-only HTTP server for the interactive Causal SSOT Workbench."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
from pathlib import Path
import socket
import sqlite3
import threading
from typing import Any
from urllib.parse import urlsplit
import webbrowser

from causal_ssot.html_renderer import build_workbench_html, render_workbench_html
from causal_ssot.propagator import CausalPropagator

MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap


def _is_loopback_peer(raw_ip: str) -> bool:
    if not raw_ip:
        return False
    text = raw_ip.strip()
    if text.lower() == "localhost":
        return True
    try:
        addr = ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


def _is_loopback_host_header(host_header: str | None) -> bool:
    if not host_header:
        return False
    raw = host_header.strip()
    if not raw:
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        hostname = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
    else:
        if ":" in raw:
            hostname, port_str = raw.rsplit(":", 1)
            if not port_str.isdigit():
                return False
        else:
            hostname = raw
    return _is_loopback_peer(hostname)


def _is_allowed_origin(origin_header: str | None) -> bool:
    if origin_header is None:
        return True
    raw = origin_header.strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        return False
    return _is_loopback_peer(parsed.hostname or "")


def _normalize_route_path(raw_path: str) -> str:
    path = urlsplit(raw_path).path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path


def _parse_simulate_payload(payload: Any) -> tuple[dict[str, Any], str, str | None]:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    patch = payload.get("patch")
    if not isinstance(patch, dict):
        raise ValueError("patch must be a JSON object")

    reason_raw = payload.get("reason", "")
    if reason_raw is None:
        reason = ""
    elif isinstance(reason_raw, str):
        reason = reason_raw
    else:
        raise ValueError("reason must be a string")

    as_of_raw = payload.get("asOfDate") if "asOfDate" in payload else payload.get("as_of_date")
    if as_of_raw is not None and not isinstance(as_of_raw, str):
        raise ValueError("asOfDate must be an ISO date string")

    return patch, reason, as_of_raw


def _parse_commit_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    patch = payload.get("patch")
    if not isinstance(patch, dict) or not patch:
        raise ValueError("patch must be a non-empty JSON object")

    actor_raw = payload.get("actor")
    if actor_raw is None:
        actor = "engineer"
    elif isinstance(actor_raw, str):
        actor = actor_raw.strip() or "engineer"
    else:
        raise ValueError("actor must be a string")

    reason_raw = payload.get("reason")
    if reason_raw is None:
        reason = "更新事实库并触发因果级联传播"
    elif isinstance(reason_raw, str):
        reason = reason_raw
    else:
        raise ValueError("reason must be a string")

    source_ref_raw = payload.get("sourceRef") if "sourceRef" in payload else payload.get("source_ref")
    if source_ref_raw is not None and not isinstance(source_ref_raw, str):
        raise ValueError("sourceRef must be a string")

    as_of_raw = payload.get("asOfDate") if "asOfDate" in payload else payload.get("as_of_date")
    if as_of_raw is not None and not isinstance(as_of_raw, str):
        raise ValueError("asOfDate must be an ISO date string")

    compile_raw = payload.get("compileEmbeds") if "compileEmbeds" in payload else payload.get("compile_embeds", True)
    if not isinstance(compile_raw, bool):
        raise ValueError("compileEmbeds must be a boolean")

    sync_raw = payload.get("syncHtmlBars") if "syncHtmlBars" in payload else payload.get("sync_html_bars", True)
    if not isinstance(sync_raw, bool):
        raise ValueError("syncHtmlBars must be a boolean")

    return {
        "patch": patch,
        "actor": actor,
        "reason": reason,
        "source_ref": source_ref_raw,
        "as_of_date": as_of_raw,
        "compile_embeds": compile_raw,
        "sync_html_bars": sync_raw,
    }


def _parse_ack_payload(payload: Any) -> tuple[str, str, str]:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")
    issue_id_raw = payload.get("issueId") if payload.get("issueId") is not None else payload.get("issue_id")
    if not isinstance(issue_id_raw, str) or not issue_id_raw.strip():
        raise ValueError("issueId must be a non-empty string")

    note_raw = payload.get("note", "")
    if note_raw is None:
        note = ""
    elif isinstance(note_raw, str):
        note = note_raw
    else:
        raise ValueError("note must be a string")

    actor_raw = payload.get("actor")
    if actor_raw is None:
        actor = "engineer"
    elif isinstance(actor_raw, str):
        actor = actor_raw.strip() or "engineer"
    else:
        raise ValueError("actor must be a string")

    return issue_id_raw.strip(), note, actor


class CausalWorkbenchServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a CausalPropagator instance and per-server synchronization lock."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        prop: CausalPropagator,
        *,
        html_path: Path | None = None,
        verbose: bool = False,
    ) -> None:
        self.prop = prop
        self.prop_lock = threading.Lock()
        self.html_path = Path(html_path).resolve() if html_path is not None else None
        self.verbose = verbose
        if ":" in str(server_address[0]):
            self.address_family = socket.AF_INET6
        super().__init__(server_address, _CausalRequestHandler)


class _CausalRequestHandler(BaseHTTPRequestHandler):
    server: CausalWorkbenchServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if getattr(self.server, "verbose", False):
            super().log_message(format, *args)

    def _add_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_bytes(
        self,
        status: HTTPStatus,
        content_type: str,
        body: bytes,
        *,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._add_security_headers()
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _drain_small_body(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return
        try:
            length = int(raw_len.strip())
        except ValueError:
            return
        if 0 < length <= 65536:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _send_error_json(self, status: HTTPStatus, error_code: str, message: str) -> None:
        self._send_json(status, {"ok": False, "error": error_code, "message": message})

    def _check_loopback(self) -> bool:
        peer_ip = self.client_address[0] if self.client_address else ""
        if not _is_loopback_peer(peer_ip):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "local_only",
                "Causal SSOT Workbench server only accepts loopback connections (127.0.0.1 / ::1 / localhost).",
            )
            return False
        if not _is_loopback_host_header(self.headers.get("Host")):
            self._drain_small_body()
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "invalid_host",
                "Host header must refer to a loopback address.",
            )
            return False
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            self._drain_small_body()
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "cross_site_blocked",
                "Cross-site browser requests are forbidden on the local Causal SSOT API.",
            )
            return False
        if not _is_allowed_origin(self.headers.get("Origin")):
            self._drain_small_body()
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "invalid_origin",
                "Origin header must refer to a loopback address.",
            )
            return False
        return True

    def _require_json_content_type(self) -> bool:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._drain_small_body()
            self._send_error_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "unsupported_media_type",
                "POST endpoints require Content-Type: application/json.",
            )
            return False
        return True

    def _read_json_body(self) -> Any:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("Missing Content-Length header")
        try:
            length = int(raw_len.strip())
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0:
            raise ValueError("Negative Content-Length header")
        if length > MAX_BODY_BYTES:
            raise ValueError(f"Request body exceeds limit of {MAX_BODY_BYTES} bytes")
        if length == 0:
            raise ValueError("Request body must not be empty")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _refresh_html_file_if_configured(self) -> None:
        if self.server.html_path is not None:
            build_workbench_html(self.server.prop, self.server.html_path, api_base="/api/causal")

    def _dispatch(self, method: str) -> None:
        if not self._check_loopback():
            return

        path = _normalize_route_path(self.path)
        try:
            if method in ("GET", "HEAD") and path in ("/", "/workbench.html"):
                with self.server.prop_lock:
                    html_text = render_workbench_html(self.server.prop, api_base="/api/causal")
                body = html_text.encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    body,
                    head_only=(method == "HEAD"),
                )
                return

            if method == "HEAD" and path in ("/state", "/api/causal/state"):
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", b"", head_only=True)
                return

            if method == "GET" and path in ("/state", "/api/causal/state"):
                with self.server.prop_lock:
                    state = self.server.prop.read_state()
                self._send_json(HTTPStatus.OK, state)
                return

            if method == "HEAD" and path in ("/build-info", "/api/causal/build-info"):
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", b"", head_only=True)
                return

            if method == "GET" and path in ("/build-info", "/api/causal/build-info"):
                from causal_ssot.build import current_build_info  # noqa: PLC0415

                with self.server.prop_lock:
                    state = self.server.prop.read_state(auto_init=False)
                    info = current_build_info(self.server.prop, int(state.get("rev", 0)))
                    bc = getattr(self.server.prop, "build_config", None)
                    if bc is not None and bc.manifest_path.is_file():
                        try:
                            m = json.loads(bc.manifest_path.read_text(encoding="utf-8"))
                            info["manifestUpstreamSha256"] = m.get("upstreamSha256", "")
                            info["manifestFactsRev"] = m.get("factsRev")
                        except (OSError, json.JSONDecodeError):
                            pass
                self._send_json(HTTPStatus.OK, info)
                return

            if method == "POST" and path in ("/simulate", "/api/causal/simulate"):
                if not self._require_json_content_type():
                    return
                patch, reason, as_of_date = _parse_simulate_payload(self._read_json_body())
                with self.server.prop_lock:
                    res = self.server.prop.simulate(patch, reason=reason, as_of_date=as_of_date)
                self._send_json(HTTPStatus.OK, res)
                return

            if method == "POST" and path in ("/commit", "/api/causal/commit"):
                if not self._require_json_content_type():
                    return
                args = _parse_commit_payload(self._read_json_body())
                with self.server.prop_lock:
                    res = self.server.prop.commit(
                        args["patch"],
                        actor=args["actor"],
                        reason=args["reason"],
                        source_ref=args["source_ref"],
                        as_of_date=args["as_of_date"],
                        compile_embeds=args["compile_embeds"],
                        sync_html_bars=args["sync_html_bars"],
                    )
                    self._refresh_html_file_if_configured()
                self._send_json(HTTPStatus.OK, res)
                return

            if method == "POST" and path in ("/issues/ack", "/api/causal/issues/ack"):
                if not self._require_json_content_type():
                    return
                issue_id, note, actor = _parse_ack_payload(self._read_json_body())
                with self.server.prop_lock:
                    res = self.server.prop.ack(issue_id, note, actor=actor)
                    self._refresh_html_file_if_configured()
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Unknown endpoint: {method} {path}")
        except KeyError as exc:
            msg = str(exc.args[0]) if exc.args else str(exc)
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", msg)
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
        except PermissionError as exc:
            self._send_error_json(HTTPStatus.FORBIDDEN, "read_only_project", str(exc))
        except (OSError, sqlite3.Error) as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "storage_error", f"Storage error: {exc}")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_POST(self) -> None:
        self._dispatch("POST")


def create_server(
    prop: CausalPropagator,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    html_path: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a loopback-bound ThreadingHTTPServer serving the Causal SSOT Workbench and JSON API."""
    if not _is_loopback_peer(host):
        raise ValueError(f"Refusing to bind Causal SSOT server to non-loopback host {host!r}")
    return CausalWorkbenchServer((host, port), prop, html_path=html_path)


def serve_workbench(
    prop: CausalPropagator,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    html_path: Path | None = None,
    open_browser: bool = False,
) -> None:
    """Run the local Causal SSOT Workbench HTTP server until interrupted."""
    server = create_server(prop, host=host, port=port, html_path=html_path)
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    display_host = f"[{actual_host}]" if ":" in str(actual_host) else str(actual_host)
    url = f"http://{display_host}:{actual_port}/"
    print(f"Causal SSOT Workbench listening at {url} (loopback only)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
