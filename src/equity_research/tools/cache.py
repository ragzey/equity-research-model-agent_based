"""Local SQLite cache with TTL for Yahoo, SEC, and other sourced payloads."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional, Set

logger = logging.getLogger("LocalCache")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CACHE_DIR = PROJECT_ROOT / "data" / "cache"
ISO_KEY = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: Set[str] = set()


def _env_ttl(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


TTL_STATEMENTS = _env_ttl("CACHE_TTL_STATEMENTS", 12 * 3600)
TTL_SEC = _env_ttl("CACHE_TTL_SEC", 7 * 24 * 3600)
TTL_TICKER_MAP = _env_ttl("CACHE_TTL_TICKER_MAP", 24 * 3600)
TTL_PEERS = _env_ttl("CACHE_TTL_PEERS", 12 * 3600)
TTL_BONDS = _env_ttl("CACHE_TTL_BONDS", 12 * 3600)
TTL_CONSENSUS = _env_ttl("CACHE_TTL_CONSENSUS", 12 * 3600)
TTL_TREASURY = _env_ttl("CACHE_TTL_TREASURY", 6 * 3600)
TTL_DAMODARAN = _env_ttl("CACHE_TTL_DAMODARAN", 30 * 24 * 3600)
TTL_PRICE_HISTORY = _env_ttl("CACHE_TTL_PRICE_HISTORY", 12 * 3600)
TTL_WEB = _env_ttl("CACHE_TTL_WEB", 6 * 3600)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def cache_db_path() -> Path:
    override = os.getenv("CACHE_DB_PATH", "").strip()
    if override:
        return Path(override)
    return CACHE_DIR / "pipeline_cache.sqlite"


def _connect() -> sqlite3.Connection:
    path = cache_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db_key = str(path.resolve())
    existed = path.is_file() and path.stat().st_size > 0
    connection = sqlite3.connect(path, timeout=15.0)
    try:
        if db_key not in _INITIALIZED_DBS or not existed:
            with _INIT_LOCK:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cache (
                        cache_key TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        stored_at TEXT NOT NULL
                    )
                    """
                )
                connection.commit()
                _INITIALIZED_DBS.add(db_key)
    except Exception:
        connection.close()
        raise
    return connection


def to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return value
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (datetime, date)):
        text = str(value)
        if text in {"NaT", "<NA>"}:
            return None
        return value.isoformat()
    mod = type(value).__module__ or ""
    if mod == "numpy" or mod.startswith("numpy."):
        try:
            if getattr(value, "ndim", 0) > 0 and hasattr(value, "tolist"):
                return to_jsonable(value.tolist())
            return to_jsonable(value.item())
        except Exception:
            return str(value)
    text = str(value)
    if text in {"NaT", "<NA>", "nan", "NaN"}:
        return None
    try:
        is_nan = bool(value != value)
    except (TypeError, ValueError):
        is_nan = False
    if is_nan:
        return None
    return text


def _parse_iso_key(key: str) -> Any:
    if not ISO_KEY.match(key):
        return key
    normalized = key.replace("Z", "").replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(normalized)
        return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed
    except ValueError:
        return key


def _revive(value: Any) -> Any:
    if isinstance(value, dict):
        revived: dict[Any, Any] = {}
        for key, item in value.items():
            new_key: Any = key
            if isinstance(key, str) and ISO_KEY.match(key):
                new_key = _parse_iso_key(key)
            revived[new_key] = _revive(item)
        return revived
    if isinstance(value, list):
        return [_revive(item) for item in value]
    return value


def cache_get(namespace: str, key: str, ttl_seconds: int) -> Optional[Any]:
    if ttl_seconds <= 0:
        return None
    cache_key = f"{namespace}:{key}"
    try:
        with closing(_connect()) as connection:
            try:
                row = connection.execute(
                    "SELECT payload, stored_at FROM cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            except sqlite3.OperationalError:
                _INITIALIZED_DBS.discard(str(cache_db_path().resolve()))
                return None
    except sqlite3.Error:
        logger.exception("Cache read failed for %s", cache_key)
        return None
    if not row:
        return None
    payload, stored_at = row
    try:
        raw_ts = stored_at.strip()
        if raw_ts.endswith(("Z", "z")):
            raw_ts = raw_ts[:-1] + "+00:00"
        stored = datetime.fromisoformat(raw_ts)
    except (AttributeError, TypeError, ValueError):
        return None
    if stored.tzinfo is not None:
        stored = stored.astimezone(timezone.utc).replace(tzinfo=None)
    age = (_utc_now() - stored).total_seconds()
    if age > ttl_seconds:
        return None
    try:
        return _revive(json.loads(payload))
    except (json.JSONDecodeError, TypeError):
        return None


def cache_set(namespace: str, key: str, value: Any) -> None:
    cache_key = f"{namespace}:{key}"
    try:
        payload = json.dumps(to_jsonable(value), ensure_ascii=False)
    except (TypeError, ValueError):
        logger.exception("Cache serialization failed for %s", cache_key)
        return
    stmt = """
        INSERT INTO cache (cache_key, payload, stored_at)
        VALUES (?, ?, ?)
        ON CONFLICT(cache_key) DO UPDATE SET
            payload = excluded.payload,
            stored_at = excluded.stored_at
    """
    params = (cache_key, payload, _utc_now().isoformat(timespec="seconds"))
    try:
        try:
            with closing(_connect()) as connection:
                connection.execute(stmt, params)
                connection.commit()
        except sqlite3.OperationalError:
            _INITIALIZED_DBS.discard(str(cache_db_path().resolve()))
            with closing(_connect()) as connection:
                connection.execute(stmt, params)
                connection.commit()
    except sqlite3.Error:
        logger.exception("Cache write failed for %s", cache_key)
