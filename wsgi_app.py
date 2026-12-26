"""
Pure-stdlib PEP 3333 WSGI adapter for PythonAnywhere (or any WSGI host).

Wraps the exact same CloudStore and dashboard files as ``server.py`` with
zero external dependencies.

On PythonAnywhere:
    1. Upload/clone the repository to ``/home/<username>/handwriting-cloud``
    2. In the Web tab -> WSGI configuration file, import ``application``:
           import sys
           path = '/home/<username>/handwriting-cloud'
           if path not in sys.path:
               sys.path.insert(0, path)
           from wsgi_app import application
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote

try:
    from .server import (
        DASHBOARD_DIR,
        DEFAULT_API_KEY,
        DEFAULT_DATA_DIR,
        IMAGE_MIME_MAP,
        MAX_REQUEST_BYTES,
        STATIC_MIME_MAP,
        CloudStore,
        _now_iso,
    )
except ImportError:
    from server import (  # type: ignore[no-redef]
        DASHBOARD_DIR,
        DEFAULT_API_KEY,
        DEFAULT_DATA_DIR,
        IMAGE_MIME_MAP,
        MAX_REQUEST_BYTES,
        STATIC_MIME_MAP,
        CloudStore,
        _now_iso,
    )

CORS_HEADERS: List[Tuple[str, str]] = [
    ("Access-Control-Allow-Origin", "*"),
    ("Access-Control-Allow-Headers", "Content-Type, X-API-Key, Authorization"),
    ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
]


def _status_line(code: int) -> str:
    try:
        phrase = HTTPStatus(code).phrase
    except ValueError:
        phrase = "OK"
    return f"{code} {phrase}"


def _respond_bytes(
    start_response: Callable[..., Any],
    body: bytes,
    content_type: str,
    status: int = 200,
    cache_control: str = "no-store",
) -> Iterable[bytes]:
    headers = (
        CORS_HEADERS
        + [
            ("Content-Type", content_type),
            ("Cache-Control", cache_control),
            ("Content-Length", str(len(body))),
        ]
    )
    start_response(_status_line(status), headers)
    return [body]


def _respond_json(
    start_response: Callable[..., Any],
    payload: Dict[str, Any],
    status: int = 200,
) -> Iterable[bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _respond_bytes(
        start_response,
        body,
        "application/json; charset=utf-8",
        status=status,
        cache_control="no-store",
    )


def _check_auth(environ: Dict[str, Any], expected_key: str) -> bool:
    if not expected_key:
        return True
    provided = str(environ.get("HTTP_X_API_KEY") or "").strip()
    if not provided:
        auth = str(environ.get("HTTP_AUTHORIZATION") or "").strip()
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
    return bool(provided) and hmac.compare_digest(provided, expected_key)


def _read_json_body(
    environ: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
    raw_len = str(environ.get("CONTENT_LENGTH") or "0").strip()
    try:
        length = int(raw_len) if raw_len else 0
    except ValueError:
        return None, (400, "Invalid Content-Length")
    if length < 0 or length > MAX_REQUEST_BYTES:
        return None, (413, f"Payload exceeds {MAX_REQUEST_BYTES // (1024 * 1024)} MB")
    stream = environ.get("wsgi.input")
    raw = stream.read(length) if (stream is not None and length > 0) else b"{}"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, (400, f"Invalid JSON: {exc}")
    if not isinstance(data, dict):
        return None, (400, "JSON root must be an object")
    return data, None


def create_wsgi_app(
    data_dir: Path | str | None = None,
    api_key: Optional[str] = None,
    dashboard_dir: Path = DASHBOARD_DIR,
) -> Callable[[Dict[str, Any], Callable[..., Any]], Iterable[bytes]]:
    resolved_data = Path(data_dir) if data_dir is not None else Path(
        os.environ.get("CLOUD_DATA_DIR") or DEFAULT_DATA_DIR
    )
    resolved_key = (
        os.environ.get("CLOUD_API_KEY", DEFAULT_API_KEY)
        if api_key is None
        else api_key
    )
    store = CloudStore(resolved_data)
    dash_root = Path(dashboard_dir).resolve()

    def app(environ: Dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        method = str(environ.get("REQUEST_METHOD") or "GET").upper()
        path = unquote(str(environ.get("PATH_INFO") or "/"))
        query = parse_qs(str(environ.get("QUERY_STRING") or ""))

        if method == "OPTIONS":
            headers = CORS_HEADERS + [("Content-Length", "0")]
            start_response(_status_line(HTTPStatus.NO_CONTENT), headers)
            return [b""]

        if method in ("GET", "HEAD"):
            if path == "/api/health":
                counts = store.counts()
                return _respond_json(
                    start_response,
                    {
                        "status": "ok",
                        "service": "handwriting-cloud",
                        "group": "26310",
                        "auth_required": bool(resolved_key),
                        "attempts_count": counts["attempts"],
                        "batches_count": counts["batches"],
                        "server_time": _now_iso(),
                    },
                )

            if path == "/api/dashboard":
                device = (query.get("device") or [""])[0].strip()
                child = (query.get("child") or [""])[0].strip()
                return _respond_json(
                    start_response,
                    store.get_dashboard(device_filter=device, child_filter=child),
                )

            if path.startswith("/uploads/"):
                rel = path[len("/uploads/"):]
                if not rel or "/" in rel or "\\" in rel or ".." in rel:
                    return _respond_json(
                        start_response,
                        {"status": "error", "error": "Invalid upload path"},
                        status=400,
                    )
                fname = Path(rel).name
                uploads_root = store.uploads_dir.resolve()
                target = (uploads_root / fname).resolve()
                if target.parent != uploads_root or not target.is_file():
                    return _respond_json(
                        start_response,
                        {"status": "error", "error": "File not found"},
                        status=404,
                    )
                mime = IMAGE_MIME_MAP.get(target.suffix.lower(), "application/octet-stream")
                body = b"" if method == "HEAD" else target.read_bytes()
                return _respond_bytes(
                    start_response,
                    body,
                    mime,
                    status=200,
                    cache_control="public, max-age=3600",
                )

            rel_path = "index.html" if path in ("", "/") else path.lstrip("/")
            if ".." in rel_path or "\\" in rel_path:
                return _respond_json(
                    start_response,
                    {"status": "error", "error": "Forbidden"},
                    status=403,
                )
            candidate = (dash_root / rel_path).resolve()
            if dash_root not in candidate.parents and candidate != dash_root:
                return _respond_json(
                    start_response,
                    {"status": "error", "error": "Forbidden"},
                    status=403,
                )
            if not candidate.is_file():
                return _respond_json(
                    start_response,
                    {"status": "error", "error": "Not found"},
                    status=404,
                )
            ext = candidate.suffix.lower()
            mime = (
                STATIC_MIME_MAP.get(ext)
                or mimetypes.guess_type(candidate.name)[0]
                or "application/octet-stream"
            )
            body = b"" if method == "HEAD" else candidate.read_bytes()
            return _respond_bytes(
                start_response,
                body,
                mime,
                status=200,
                cache_control="no-cache",
            )

        if method == "POST":
            if path in ("/api/attempts", "/api/batches", "/api/reset"):
                if not _check_auth(environ, resolved_key):
                    return _respond_json(
                        start_response,
                        {
                            "status": "error",
                            "error": "Unauthorized: invalid or missing API key",
                        },
                        status=401,
                    )

            if path == "/api/attempts":
                data, err = _read_json_body(environ)
                if err is not None:
                    return _respond_json(
                        start_response,
                        {"status": "error", "error": err[1]},
                        status=err[0],
                    )
                assert data is not None
                try:
                    res = store.save_attempt(data)
                except ValueError as exc:
                    return _respond_json(
                        start_response,
                        {"status": "error", "error": str(exc)},
                        status=400,
                    )
                return _respond_json(
                    start_response,
                    res,
                    status=200 if res["duplicate"] else 201,
                )

            if path == "/api/batches":
                data, err = _read_json_body(environ)
                if err is not None:
                    return _respond_json(
                        start_response,
                        {"status": "error", "error": err[1]},
                        status=err[0],
                    )
                assert data is not None
                try:
                    res = store.save_batch(data)
                except ValueError as exc:
                    return _respond_json(
                        start_response,
                        {"status": "error", "error": str(exc)},
                        status=400,
                    )
                return _respond_json(
                    start_response,
                    res,
                    status=200 if res["duplicate"] else 201,
                )

            if path == "/api/reset":
                return _respond_json(start_response, store.reset(), status=200)

            return _respond_json(
                start_response,
                {"status": "error", "error": "Not found"},
                status=404,
            )

        return _respond_json(
            start_response,
            {"status": "error", "error": "Method not allowed"},
            status=405,
        )

    return app


# Module-level WSGI callable for PythonAnywhere / gunicorn / waitress
application = create_wsgi_app()
