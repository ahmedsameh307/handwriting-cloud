"""
Zero-dependency Cloud Server for Group 26310 Smart Handwriting Device.

Uses only Python 3.11+ standard library (ThreadingHTTPServer + sqlite3 WAL).
Runs identically on Render.com / Railway.app or locally on a laptop hotspot
as an offline exhibition fallback.

Environment variables:
    PORT            Listening port (default: 8000)
    HOST            Bind address (default: 0.0.0.0)
    CLOUD_API_KEY   Shared key for POST endpoints (default: "group26310";
                    set to "" to disable auth)
    CLOUD_DATA_DIR  Directory for SQLite DB & uploaded images
                    (default: cloud_server/data)
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import mimetypes
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
DASHBOARD_DIR = BASE_DIR / "dashboard"
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8000
DEFAULT_API_KEY = "group26310"

MAX_REQUEST_BYTES = 4 * 1024 * 1024   # 4 MB JSON body cap
MAX_IMAGE_BYTES = 2 * 1024 * 1024     # 2 MB decoded image cap
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
IMAGE_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
STATIC_MIME_MAP = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_slug(value: str, fallback: str = "item", max_len: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip()).strip("_")
    return (cleaned or fallback)[:max_len]


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _normalize_ext(filename: str) -> str:
    ext = Path(str(filename or "")).suffix.lower()
    if ext == ".jpeg":
        return ".jpg"
    return ext if ext in ALLOWED_IMAGE_EXTS else ".jpg"


def _sniff_image_ext(raw: bytes, hint_ext: str = ".jpg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return ".webp"
    return _normalize_ext(hint_ext)


def _compute_cer_and_acc(
    normalized_distance: Optional[float],
    letter_accuracy_pct: Optional[float],
) -> Tuple[float, float, float]:
    """Return (normalized_distance 0..1+, cer_pct, char_accuracy_pct) CER-first."""
    if normalized_distance is not None:
        norm = max(0.0, float(normalized_distance))
        cer_pct = round(norm * 100.0, 2)
        char_acc = round(_clamp(100.0 - cer_pct, 0.0, 100.0), 2)
        return round(norm, 4), cer_pct, char_acc
    acc = _clamp(float(letter_accuracy_pct or 0.0), 0.0, 100.0)
    cer_pct = round(100.0 - acc, 2)
    norm = round(cer_pct / 100.0, 4)
    return norm, cer_pct, round(acc, 2)


class CloudStore:
    """Thread-safe SQLite store (WAL mode) + safe image storage."""

    def __init__(self, data_dir: Path | str | None = None):
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.uploads_dir = self.data_dir / "uploads"
        self.db_path = self.data_dir / "handwriting_cloud.db"
        self._lock = threading.Lock()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS attempts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        child_id TEXT NOT NULL,
                        attempt_id INTEGER NOT NULL,
                        timestamp TEXT NOT NULL,
                        received_at TEXT NOT NULL,
                        word_id TEXT NOT NULL,
                        expected_word TEXT NOT NULL,
                        recognized_word TEXT NOT NULL,
                        word_attempt_no INTEGER NOT NULL DEFAULT 1,
                        tier TEXT NOT NULL DEFAULT 'retry',
                        stars INTEGER NOT NULL DEFAULT 0,
                        points INTEGER NOT NULL DEFAULT 0,
                        edit_distance INTEGER NOT NULL DEFAULT 0,
                        normalized_distance REAL NOT NULL DEFAULT 1.0,
                        letter_accuracy_pct REAL NOT NULL DEFAULT 0.0,
                        response_time_ms REAL NOT NULL DEFAULT 0.0,
                        selected_variant TEXT NOT NULL DEFAULT '',
                        dbnet_success INTEGER,
                        dbnet_confidence REAL,
                        variants_json TEXT NOT NULL DEFAULT '[]',
                        image_file TEXT NOT NULL DEFAULT '',
                        attempt_dir TEXT NOT NULL DEFAULT '',
                        extra_json TEXT NOT NULL DEFAULT '{}',
                        UNIQUE(device_id, child_id, attempt_id, timestamp)
                    );

                    CREATE INDEX IF NOT EXISTS idx_attempts_device_child
                        ON attempts(device_id, child_id);
                    CREATE INDEX IF NOT EXISTS idx_attempts_ts
                        ON attempts(timestamp DESC);

                    CREATE TABLE IF NOT EXISTS batches (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL,
                        child_id TEXT NOT NULL,
                        batch_no INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        received_at TEXT NOT NULL,
                        batch_size INTEGER NOT NULL DEFAULT 5,
                        summary_json TEXT NOT NULL,
                        comparison_json TEXT NOT NULL,
                        cumulative_json TEXT NOT NULL,
                        attempts_json TEXT NOT NULL DEFAULT '[]',
                        overall_trend TEXT NOT NULL DEFAULT 'baseline',
                        avg_normalized_distance REAL NOT NULL DEFAULT 1.0,
                        avg_letter_accuracy_pct REAL NOT NULL DEFAULT 0.0,
                        avg_stars REAL NOT NULL DEFAULT 0.0,
                        total_points INTEGER NOT NULL DEFAULT 0,
                        avg_response_time_ms REAL NOT NULL DEFAULT 0.0,
                        perfect INTEGER NOT NULL DEFAULT 0,
                        close INTEGER NOT NULL DEFAULT 0,
                        retry INTEGER NOT NULL DEFAULT 0,
                        UNIQUE(device_id, child_id, batch_no, created_at)
                    );

                    CREATE INDEX IF NOT EXISTS idx_batches_device_child
                        ON batches(device_id, child_id);
                    CREATE INDEX IF NOT EXISTS idx_batches_no
                        ON batches(batch_no ASC);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _save_image_b64(
        self,
        image_b64: str,
        *,
        device_id: str,
        child_id: str,
        attempt_id: int,
        timestamp: str,
        expected_word: str,
        filename_hint: str = "",
    ) -> str:
        text = str(image_b64 or "").strip()
        if not text:
            return ""
        # Strip optional data URL prefix: data:image/jpeg;base64,...
        if text.startswith("data:") and "," in text:
            text = text.split(",", 1)[1].strip()
        try:
            raw = base64.b64decode(text, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"Invalid base64 image data: {exc}") from exc
        if not raw:
            return ""
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError(
                f"Image exceeds max allowed size ({MAX_IMAGE_BYTES // (1024 * 1024)} MB)"
            )

        ext = _sniff_image_ext(raw, _normalize_ext(filename_hint))
        digest = hashlib.sha256(
            f"{device_id}|{child_id}|{attempt_id}|{timestamp}".encode("utf-8")
        ).hexdigest()[:10]
        fname = (
            f"{_safe_slug(device_id, 'dev', 16)}_"
            f"a{attempt_id:04d}_{_safe_slug(expected_word, 'word', 16)}_{digest}{ext}"
        )
        # Strict safety: keep strictly inside uploads_dir with basename only.
        fname = Path(fname).name
        target = (self.uploads_dir / fname).resolve()
        if target.parent != self.uploads_dir.resolve():
            raise ValueError("Invalid upload filename")
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, target)
        return fname

    def save_attempt(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Attempt payload must be a JSON object")

        device_id = str(payload.get("device_id") or "unknown-device").strip()[:80]
        child_id = str(payload.get("child_id") or "default").strip()[:80]
        attempt_id = _to_int(payload.get("attempt_id"), 0)
        timestamp = str(payload.get("timestamp") or _now_iso()).strip()[:64]
        expected_word = str(payload.get("expected_word") or "").strip()[:120]
        recognized_word = str(payload.get("recognized_word") or "")[:120]
        word_id = str(payload.get("word_id") or "").strip()[:64]

        if not expected_word and not word_id:
            raise ValueError("Missing expected_word / word_id")

        norm_raw = payload.get("normalized_distance")
        acc_raw = payload.get("letter_accuracy_pct")
        norm, _cer_pct, char_acc = _compute_cer_and_acc(
            None if norm_raw is None else _to_float(norm_raw, 1.0),
            None if acc_raw is None else _to_float(acc_raw, 0.0),
        )

        tier = str(payload.get("tier") or "retry").strip().lower()
        if tier not in {"perfect", "close", "retry"}:
            tier = "retry"

        image_b64 = payload.get("image_b64")
        image_file = ""
        if image_b64:
            image_file = self._save_image_b64(
                str(image_b64),
                device_id=device_id,
                child_id=child_id,
                attempt_id=attempt_id,
                timestamp=timestamp,
                expected_word=expected_word,
                filename_hint=str(payload.get("image_filename") or "captured.jpg"),
            )

        selected_variant = str(payload.get("selected_variant") or "").strip()[:40]
        dbnet_success = payload.get("dbnet_success")
        dbnet_success_val = None if dbnet_success is None else (1 if dbnet_success else 0)
        dbnet_conf = payload.get("dbnet_confidence")
        dbnet_conf_val = None if dbnet_conf is None else round(_to_float(dbnet_conf, 0.0), 4)
        variants = payload.get("variants")
        variants_json = json.dumps(variants if isinstance(variants, list) else [], ensure_ascii=False)

        known_keys = {
            "device_id", "child_id", "attempt_id", "timestamp", "word_id",
            "expected_word", "recognized_word", "word_attempt_no", "tier",
            "stars", "points", "edit_distance", "normalized_distance",
            "letter_accuracy_pct", "response_time_ms", "selected_variant",
            "dbnet_success", "dbnet_confidence", "variants", "image_b64",
            "image_filename", "attempt_dir", "files",
        }
        extra = {k: v for k, v in payload.items() if k not in known_keys}
        extra_json = json.dumps(extra, ensure_ascii=False)
        received_at = _now_iso()

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO attempts (
                        device_id, child_id, attempt_id, timestamp, received_at,
                        word_id, expected_word, recognized_word, word_attempt_no,
                        tier, stars, points, edit_distance, normalized_distance,
                        letter_accuracy_pct, response_time_ms, selected_variant,
                        dbnet_success, dbnet_confidence, variants_json,
                        image_file, attempt_dir, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        child_id,
                        attempt_id,
                        timestamp,
                        received_at,
                        word_id,
                        expected_word,
                        recognized_word,
                        max(1, _to_int(payload.get("word_attempt_no"), 1)),
                        tier,
                        max(0, _to_int(payload.get("stars"), 0)),
                        max(0, _to_int(payload.get("points"), 0)),
                        max(0, _to_int(payload.get("edit_distance"), 0)),
                        norm,
                        char_acc,
                        round(max(0.0, _to_float(payload.get("response_time_ms"), 0.0)), 1),
                        selected_variant,
                        dbnet_success_val,
                        dbnet_conf_val,
                        variants_json,
                        image_file,
                        str(payload.get("attempt_dir") or "")[:240],
                        extra_json,
                    ),
                )
                duplicate = cur.rowcount == 0
                if duplicate:
                    # Enrich duplicate row if image/variant metadata arrived later
                    row = conn.execute(
                        """
                        SELECT id, image_file, selected_variant, variants_json
                        FROM attempts
                        WHERE device_id = ? AND child_id = ? AND attempt_id = ? AND timestamp = ?
                        """,
                        (device_id, child_id, attempt_id, timestamp),
                    ).fetchone()
                    if row is not None:
                        updates = []
                        params: List[Any] = []
                        if image_file and not row["image_file"]:
                            updates.append("image_file = ?")
                            params.append(image_file)
                        if selected_variant and not row["selected_variant"]:
                            updates.append("selected_variant = ?")
                            params.append(selected_variant)
                        if isinstance(variants, list) and variants and row["variants_json"] in ("", "[]"):
                            updates.append("variants_json = ?")
                            params.append(variants_json)
                        if updates:
                            params.append(row["id"])
                            conn.execute(
                                f"UPDATE attempts SET {', '.join(updates)} WHERE id = ?",
                                params,
                            )
                        row_id = int(row["id"])
                        stored_image = image_file if (image_file and not row["image_file"]) else str(row["image_file"] or "")
                    else:
                        row_id = 0
                        stored_image = image_file
                else:
                    row_id = int(cur.lastrowid or 0)
                    stored_image = image_file
                conn.commit()
            finally:
                conn.close()

        return {
            "status": "ok",
            "id": row_id,
            "duplicate": duplicate,
            "attempt_id": attempt_id,
            "device_id": device_id,
            "child_id": child_id,
            "image_url": f"/uploads/{stored_image}" if stored_image else "",
        }

    def save_batch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Batch payload must be a JSON object")

        device_id = str(payload.get("device_id") or "unknown-device").strip()[:80]
        child_id = str(payload.get("child_id") or "default").strip()[:80]
        batch_no = _to_int(payload.get("batch_no"), 0)
        created_at = str(payload.get("created_at") or _now_iso()).strip()[:64]
        batch_size = max(1, _to_int(payload.get("batch_size"), 5))

        summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
        comparison = (
            payload.get("improvement_vs_previous_batch")
            if isinstance(payload.get("improvement_vs_previous_batch"), dict)
            else {}
        )
        cumulative = payload.get("cumulative") if isinstance(payload.get("cumulative"), dict) else {}
        attempts = payload.get("attempts") if isinstance(payload.get("attempts"), list) else []

        norm_raw = summary.get("avg_normalized_distance")
        acc_raw = summary.get("avg_letter_accuracy_pct")
        norm, _cer_pct, char_acc = _compute_cer_and_acc(
            None if norm_raw is None else _to_float(norm_raw, 1.0),
            None if acc_raw is None else _to_float(acc_raw, 0.0),
        )

        overall_trend = str(comparison.get("overall_trend") or "baseline").strip().lower()
        received_at = _now_iso()

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO batches (
                        device_id, child_id, batch_no, created_at, received_at,
                        batch_size, summary_json, comparison_json, cumulative_json,
                        attempts_json, overall_trend, avg_normalized_distance,
                        avg_letter_accuracy_pct, avg_stars, total_points,
                        avg_response_time_ms, perfect, close, retry
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        child_id,
                        batch_no,
                        created_at,
                        received_at,
                        batch_size,
                        json.dumps(summary, ensure_ascii=False),
                        json.dumps(comparison, ensure_ascii=False),
                        json.dumps(cumulative, ensure_ascii=False),
                        json.dumps(attempts, ensure_ascii=False),
                        overall_trend,
                        norm,
                        char_acc,
                        round(_to_float(summary.get("avg_stars"), 0.0), 2),
                        _to_int(summary.get("total_points"), 0),
                        round(_to_float(summary.get("avg_response_time_ms"), 0.0), 1),
                        _to_int(summary.get("perfect"), 0),
                        _to_int(summary.get("close"), 0),
                        _to_int(summary.get("retry"), 0),
                    ),
                )
                duplicate = cur.rowcount == 0
                if duplicate:
                    row = conn.execute(
                        """
                        SELECT id FROM batches
                        WHERE device_id = ? AND child_id = ? AND batch_no = ? AND created_at = ?
                        """,
                        (device_id, child_id, batch_no, created_at),
                    ).fetchone()
                    row_id = int(row["id"]) if row else 0
                else:
                    row_id = int(cur.lastrowid or 0)
                conn.commit()
            finally:
                conn.close()

        # Also backfill any attempts inside the batch payload that weren't posted individually
        backfilled = 0
        for item in attempts:
            if not isinstance(item, dict):
                continue
            item_copy = dict(item)
            item_copy.setdefault("device_id", device_id)
            item_copy.setdefault("child_id", child_id)
            try:
                res = self.save_attempt(item_copy)
                if not res["duplicate"]:
                    backfilled += 1
            except ValueError:
                continue

        return {
            "status": "ok",
            "id": row_id,
            "duplicate": duplicate,
            "batch_no": batch_no,
            "device_id": device_id,
            "child_id": child_id,
            "backfilled_attempts": backfilled,
        }

    def counts(self) -> Dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                a = conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
                b = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
                return {"attempts": int(a), "batches": int(b)}
            finally:
                conn.close()

    def reset(self) -> Dict[str, Any]:
        removed_files = 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM attempts")
                conn.execute("DELETE FROM batches")
                conn.commit()
            finally:
                conn.close()
            for p in self.uploads_dir.iterdir():
                if p.is_file():
                    try:
                        p.unlink()
                        removed_files += 1
                    except OSError:
                        pass
        return {"status": "ok", "removed_uploads": removed_files}

    def get_dashboard(
        self,
        device_filter: str = "",
        child_filter: str = "",
    ) -> Dict[str, Any]:
        where_parts: List[str] = []
        params: List[Any] = []
        if device_filter:
            where_parts.append("device_id = ?")
            params.append(device_filter)
        if child_filter:
            where_parts.append("child_id = ?")
            params.append(child_filter)
        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        with self._lock:
            conn = self._connect()
            try:
                dev_rows = conn.execute(
                    """
                    SELECT DISTINCT device_id FROM (
                        SELECT device_id FROM attempts
                        UNION
                        SELECT device_id FROM batches
                    ) ORDER BY device_id ASC
                    """
                ).fetchall()
                child_rows = conn.execute(
                    """
                    SELECT DISTINCT child_id FROM (
                        SELECT child_id FROM attempts
                        UNION
                        SELECT child_id FROM batches
                    ) ORDER BY child_id ASC
                    """
                ).fetchall()
                attempt_rows = conn.execute(
                    f"""
                    SELECT * FROM attempts
                    {where_sql}
                    ORDER BY timestamp DESC, attempt_id DESC, id DESC
                    """,
                    params,
                ).fetchall()
                batch_rows = conn.execute(
                    f"""
                    SELECT * FROM batches
                    {where_sql}
                    ORDER BY batch_no ASC, created_at ASC, id ASC
                    """,
                    params,
                ).fetchall()
            finally:
                conn.close()

        attempts_out: List[Dict[str, Any]] = []
        for r in attempt_rows:
            norm, cer_pct, char_acc = _compute_cer_and_acc(
                r["normalized_distance"], r["letter_accuracy_pct"]
            )
            try:
                variants = json.loads(r["variants_json"] or "[]")
            except ValueError:
                variants = []
            img = str(r["image_file"] or "")
            attempts_out.append(
                {
                    "id": int(r["id"]),
                    "device_id": r["device_id"],
                    "child_id": r["child_id"],
                    "attempt_id": int(r["attempt_id"]),
                    "timestamp": r["timestamp"],
                    "received_at": r["received_at"],
                    "word_id": r["word_id"],
                    "expected_word": r["expected_word"],
                    "recognized_word": r["recognized_word"],
                    "word_attempt_no": int(r["word_attempt_no"]),
                    "tier": r["tier"],
                    "stars": int(r["stars"]),
                    "points": int(r["points"]),
                    "edit_distance": int(r["edit_distance"]),
                    "normalized_distance": norm,
                    "cer_pct": cer_pct,
                    "char_accuracy_pct": char_acc,
                    "letter_accuracy_pct": char_acc,
                    "response_time_ms": round(float(r["response_time_ms"]), 1),
                    "selected_variant": r["selected_variant"] or "",
                    "dbnet_success": None if r["dbnet_success"] is None else bool(r["dbnet_success"]),
                    "dbnet_confidence": r["dbnet_confidence"],
                    "variants": variants,
                    "image_url": f"/uploads/{img}" if img else "",
                    "attempt_dir": r["attempt_dir"] or "",
                }
            )

        # Build CER-first 5-attempt improvement history
        batches_out: List[Dict[str, Any]] = []
        prev_cer: Optional[float] = None
        cum_attempts = 0
        cum_cer_sum = 0.0
        for r in batch_rows:
            try:
                summary = json.loads(r["summary_json"] or "{}")
            except ValueError:
                summary = {}
            try:
                comparison = json.loads(r["comparison_json"] or "{}")
            except ValueError:
                comparison = {}
            try:
                cumulative = json.loads(r["cumulative_json"] or "{}")
            except ValueError:
                cumulative = {}

            norm, cer_pct, char_acc = _compute_cer_and_acc(
                r["avg_normalized_distance"], r["avg_letter_accuracy_pct"]
            )
            batch_attempts = max(1, _to_int(summary.get("attempts"), int(r["batch_size"])))
            cum_attempts += batch_attempts
            cum_cer_sum += cer_pct * batch_attempts
            cum_avg_cer = round(cum_cer_sum / cum_attempts, 2)

            cer_delta_pp = None if prev_cer is None else round(cer_pct - prev_cer, 2)
            trend = str(r["overall_trend"] or "baseline")
            if prev_cer is not None and trend not in {"improved", "declined", "stable", "baseline"}:
                if cer_delta_pp is not None and cer_delta_pp <= -2.0:
                    trend = "improved"
                elif cer_delta_pp is not None and cer_delta_pp >= 2.0:
                    trend = "declined"
                else:
                    trend = "stable"

            batches_out.append(
                {
                    "id": int(r["id"]),
                    "device_id": r["device_id"],
                    "child_id": r["child_id"],
                    "batch_no": int(r["batch_no"]),
                    "created_at": r["created_at"],
                    "batch_size": int(r["batch_size"]),
                    "attempts": batch_attempts,
                    "perfect": int(r["perfect"]),
                    "close": int(r["close"]),
                    "retry": int(r["retry"]),
                    "avg_normalized_distance": norm,
                    "avg_cer_pct": cer_pct,
                    "prev_cer_pct": prev_cer,
                    "cer_delta_pp": cer_delta_pp,
                    "avg_char_accuracy_pct": char_acc,
                    "avg_letter_accuracy_pct": char_acc,
                    "avg_stars": round(float(r["avg_stars"]), 2),
                    "total_points": int(r["total_points"]),
                    "avg_response_time_ms": round(float(r["avg_response_time_ms"]), 1),
                    "trend": trend,
                    "cumulative_attempts": _to_int(cumulative.get("attempts"), cum_attempts),
                    "cumulative_avg_cer_pct": cum_avg_cer,
                    "metrics": comparison.get("metrics", {}),
                }
            )
            prev_cer = cer_pct

        # Compute KPIs (CER-first)
        total_attempts = len(attempts_out)
        perfect_count = sum(1 for a in attempts_out if a["tier"] == "perfect")
        close_count = sum(1 for a in attempts_out if a["tier"] == "close")
        retry_count = total_attempts - perfect_count - close_count
        if total_attempts > 0:
            avg_cer = round(sum(a["cer_pct"] for a in attempts_out) / total_attempts, 2)
            avg_char_acc = round(_clamp(100.0 - avg_cer, 0.0, 100.0), 2)
            total_stars = sum(a["stars"] for a in attempts_out)
            total_points = sum(a["points"] for a in attempts_out)
            avg_rt_ms = round(sum(a["response_time_ms"] for a in attempts_out) / total_attempts, 1)
            images_count = sum(1 for a in attempts_out if a["image_url"])
        else:
            avg_cer = 0.0
            avg_char_acc = 0.0
            total_stars = 0
            total_points = 0
            avg_rt_ms = 0.0
            images_count = 0

        latest_batch = batches_out[-1] if batches_out else None

        # Per-word student mastery (grouped case-insensitively by expected_word)
        word_groups: Dict[str, List[Dict[str, Any]]] = {}
        for a in attempts_out:
            key = (a["expected_word"] or a["word_id"] or "unknown").strip().lower()
            word_groups.setdefault(key, []).append(a)

        word_mastery: List[Dict[str, Any]] = []
        for key, items in word_groups.items():
            # items are already ordered newest-first
            latest = items[0]
            w_avg_cer = round(sum(x["cer_pct"] for x in items) / len(items), 2)
            w_best_cer = round(min(x["cer_pct"] for x in items), 2)
            w_perfect = sum(1 for x in items if x["tier"] == "perfect")
            w_close = sum(1 for x in items if x["tier"] == "close")
            w_retry = len(items) - w_perfect - w_close
            if w_best_cer == 0.0 or w_avg_cer <= 20.0:
                status = "mastered" if w_perfect > 0 else "on_track"
            elif w_avg_cer <= 40.0:
                status = "practicing"
            else:
                status = "needs_focus"
            word_mastery.append(
                {
                    "word": latest["expected_word"] or key,
                    "word_id": latest["word_id"],
                    "attempts": len(items),
                    "perfect": w_perfect,
                    "close": w_close,
                    "retry": w_retry,
                    "avg_cer_pct": w_avg_cer,
                    "best_cer_pct": w_best_cer,
                    "latest_cer_pct": latest["cer_pct"],
                    "avg_char_accuracy_pct": round(_clamp(100.0 - w_avg_cer, 0.0, 100.0), 2),
                    "last_recognized": latest["recognized_word"],
                    "last_tier": latest["tier"],
                    "last_timestamp": latest["timestamp"],
                    "mastery_status": status,
                }
            )
        word_mastery.sort(key=lambda w: (-w["attempts"], w["avg_cer_pct"], w["word"].lower()))

        recent_chron = list(reversed(attempts_out[:60]))

        return {
            "server_time": _now_iso(),
            "filters": {"device": device_filter, "child": child_filter},
            "devices": [r["device_id"] for r in dev_rows],
            "children": [r["child_id"] for r in child_rows],
            "kpis": {
                "total_attempts": total_attempts,
                "total_batches": len(batches_out),
                "images_count": images_count,
                "avg_cer_pct": avg_cer,
                "avg_char_accuracy_pct": avg_char_acc,
                "perfect_count": perfect_count,
                "close_count": close_count,
                "retry_count": retry_count,
                "total_stars": total_stars,
                "total_points": total_points,
                "avg_response_time_ms": avg_rt_ms,
                "latest_batch_no": latest_batch["batch_no"] if latest_batch else 0,
                "latest_batch_trend": latest_batch["trend"] if latest_batch else "none",
                "latest_batch_cer_pct": latest_batch["avg_cer_pct"] if latest_batch else None,
                "latest_batch_cer_delta_pp": latest_batch["cer_delta_pp"] if latest_batch else None,
            },
            "attempts": attempts_out,
            "recent_attempts_chronological": recent_chron,
            "batches": batches_out,
            "word_mastery": word_mastery,
        }


class HandwritingCloudServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        store: CloudStore,
        api_key: str,
        dashboard_dir: Path = DASHBOARD_DIR,
    ):
        self.store = store
        self.api_key = api_key
        self.dashboard_dir = dashboard_dir
        super().__init__(server_address, handler_cls)


class CloudRequestHandler(BaseHTTPRequestHandler):
    server: HandwritingCloudServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("CLOUD_QUIET", "").strip() == "1":
            return
        super().log_message(format, *args)

    # ------------------------------------------------------------ helpers
    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache_control: str = "public, max-age=300",
    ) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected = self.server.api_key
        if not expected:
            return True
        provided = (self.headers.get("X-API-Key") or "").strip()
        if not provided:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        if not provided or not hmac.compare_digest(provided, expected):
            self._send_json({"status": "error", "error": "Unauthorized: invalid or missing API key"}, 401)
            return False
        return True

    def _read_json(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json({"status": "error", "error": "Invalid Content-Length"}, 400)
            return None
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._send_json(
                {"status": "error", "error": f"Payload exceeds {MAX_REQUEST_BYTES // (1024 * 1024)} MB"},
                413,
            )
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json({"status": "error", "error": f"Invalid JSON: {exc}"}, 400)
            return None
        if not isinstance(data, dict):
            self._send_json({"status": "error", "error": "JSON root must be an object"}, 400)
            return None
        return data

    # ------------------------------------------------------------- routes
    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path == "/api/health":
            counts = self.server.store.counts()
            self._send_json(
                {
                    "status": "ok",
                    "service": "handwriting-cloud",
                    "group": "26310",
                    "auth_required": bool(self.server.api_key),
                    "attempts_count": counts["attempts"],
                    "batches_count": counts["batches"],
                    "server_time": _now_iso(),
                }
            )
            return

        if path == "/api/dashboard":
            device = (query.get("device") or [""])[0].strip()
            child = (query.get("child") or [""])[0].strip()
            self._send_json(self.server.store.get_dashboard(device_filter=device, child_filter=child))
            return

        if path.startswith("/uploads/"):
            rel = path[len("/uploads/"):]
            if not rel or "/" in rel or "\\" in rel or ".." in rel:
                self._send_json({"status": "error", "error": "Invalid upload path"}, 400)
                return
            fname = Path(rel).name
            target = (self.server.store.uploads_dir / fname).resolve()
            if target.parent != self.server.store.uploads_dir.resolve() or not target.is_file():
                self._send_json({"status": "error", "error": "File not found"}, 404)
                return
            mime = IMAGE_MIME_MAP.get(target.suffix.lower(), "application/octet-stream")
            self._send_bytes(target.read_bytes(), mime, status=200, cache_control="public, max-age=3600")
            return

        # Serve static dashboard files
        rel_path = "index.html" if path in ("", "/") else path.lstrip("/")
        if ".." in rel_path or "\\" in rel_path:
            self._send_json({"status": "error", "error": "Forbidden"}, 403)
            return
        dash_root = self.server.dashboard_dir.resolve()
        candidate = (dash_root / rel_path).resolve()
        if dash_root not in candidate.parents and candidate != dash_root:
            self._send_json({"status": "error", "error": "Forbidden"}, 403)
            return
        if not candidate.is_file():
            self._send_json({"status": "error", "error": "Not found"}, 404)
            return
        ext = candidate.suffix.lower()
        mime = STATIC_MIME_MAP.get(ext) or mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self._send_bytes(candidate.read_bytes(), mime, status=200, cache_control="no-cache")

    def do_POST(self) -> None:
        path = unquote(urlparse(self.path).path)

        if path == "/api/attempts":
            if not self._check_auth():
                return
            data = self._read_json()
            if data is None:
                return
            try:
                res = self.server.store.save_attempt(data)
            except ValueError as exc:
                self._send_json({"status": "error", "error": str(exc)}, 400)
                return
            self._send_json(res, status=200 if res["duplicate"] else 201)
            return

        if path == "/api/batches":
            if not self._check_auth():
                return
            data = self._read_json()
            if data is None:
                return
            try:
                res = self.server.store.save_batch(data)
            except ValueError as exc:
                self._send_json({"status": "error", "error": str(exc)}, 400)
                return
            self._send_json(res, status=200 if res["duplicate"] else 201)
            return

        if path == "/api/reset":
            if not self._check_auth():
                return
            res = self.server.store.reset()
            self._send_json(res, status=200)
            return

        self._send_json({"status": "error", "error": "Not found"}, 404)


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_dir: Path | str | None = None,
    api_key: Optional[str] = None,
    dashboard_dir: Path = DASHBOARD_DIR,
) -> HandwritingCloudServer:
    resolved_key = DEFAULT_API_KEY if api_key is None else api_key
    resolved_data = Path(data_dir) if data_dir is not None else Path(
        os.environ.get("CLOUD_DATA_DIR") or DEFAULT_DATA_DIR
    )
    store = CloudStore(resolved_data)
    return HandwritingCloudServer(
        (host, port),
        CloudRequestHandler,
        store=store,
        api_key=resolved_key,
        dashboard_dir=dashboard_dir,
    )


def main() -> None:
    host = os.environ.get("HOST", DEFAULT_HOST)
    port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
    api_key = os.environ.get("CLOUD_API_KEY", DEFAULT_API_KEY)
    data_dir = os.environ.get("CLOUD_DATA_DIR") or str(DEFAULT_DATA_DIR)

    server = create_server(host=host, port=port, data_dir=data_dir, api_key=api_key)
    auth_label = "enabled" if api_key else "disabled"
    print("=" * 64)
    print("  Group 26310 — Smart Handwriting Cloud Server")
    print(f"  Dashboard : http://127.0.0.1:{server.server_port}")
    print(f"  Listening : http://{host}:{server.server_port}")
    print(f"  Data dir  : {server.store.data_dir}")
    print(f"  API Auth  : {auth_label}")
    print("=" * 64)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down cloud server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
