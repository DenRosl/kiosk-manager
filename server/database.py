"""Database access layer for Kiosk Manager (Turso / libSQL)."""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import libsql_client
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Load .env from project root (parent of server/) and server/ if present.
_SERVER_DIR = Path(__file__).resolve().parent
load_dotenv(_SERVER_DIR.parent / ".env")
load_dotenv(_SERVER_DIR / ".env")

DEFAULT_SHUTDOWN_TIME = "21:00"
VALID_COMMANDS = frozenset({"reload", "reboot", "shutdown"})
LOCAL_FALLBACK_DB_URL = f"file:{(_SERVER_DIR / 'local_kiosk.db').as_posix()}"


def compute_js_hash(custom_js: str | None) -> str | None:
    """Return the first 12 hex chars of SHA-256 for custom_js, or None if empty."""
    if not custom_js or not custom_js.strip():
        return None
    return hashlib.sha256(custom_js.encode("utf-8")).hexdigest()[:12]


def get_today_date_str() -> str:
    """Return today's date as YYYY-MM-DD in the configured timezone (TZ env var) or UTC."""
    tz_name = os.getenv("TZ", "").strip()
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
        except ZoneInfoNotFoundError:
            logger.warning("Invalid TZ '%s'; falling back to system local time.", tz_name)
    return datetime.now().strftime("%Y-%m-%d")


def get_client() -> libsql_client.Client:
    """Create an async libsql-client connected to Turso (or local SQLite for dev)."""
    raw_url = os.getenv("TURSO_DATABASE_URL", "").strip()
    auth_token = os.getenv("TURSO_AUTH_TOKEN", "").strip() or None

    if not raw_url:
        logger.warning(
            "TURSO_DATABASE_URL is not set; falling back to local SQLite at %s",
            LOCAL_FALLBACK_DB_URL,
        )
        return libsql_client.create_client(url=LOCAL_FALLBACK_DB_URL)

    # Use HTTPS instead of libsql:// WebSockets for better reliability on Render free tier.
    url = raw_url.replace("libsql://", "https://", 1) if raw_url.startswith("libsql://") else raw_url
    return libsql_client.create_client(url=url, auth_token=auth_token)


def _rows_to_dicts(result_set: libsql_client.ResultSet) -> list[dict[str, Any]]:
    """Convert a libsql ResultSet into a list of plain dictionaries."""
    columns = list(result_set.columns)
    return [dict(zip(columns, row)) for row in result_set.rows]


async def init_db(client: libsql_client.Client) -> None:
    """Create required tables and indexes if they do not exist."""
    await client.execute(
        """
        CREATE TABLE IF NOT EXISTS kiosks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            target_url TEXT NOT NULL DEFAULT '',
            custom_js TEXT,
            js_hash TEXT,
            default_shutdown_time TEXT NOT NULL DEFAULT '21:00',
            pending_command TEXT,
            last_seen TEXT,
            last_status TEXT,
            current_url TEXT
        )
        """
    )
    await client.execute(
        """
        CREATE TABLE IF NOT EXISTS schedule_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            override_date TEXT NOT NULL,
            shutdown_time TEXT NOT NULL,
            kiosk_id TEXT
        )
        """
    )
    await client.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_schedule_overrides_date_kiosk
        ON schedule_overrides (override_date, kiosk_id)
        """
    )


async def get_kiosk(client: libsql_client.Client, kiosk_id: str) -> dict[str, Any] | None:
    """Fetch a single kiosk row by ID."""
    rs = await client.execute(
        """
        SELECT
            id,
            name,
            target_url,
            custom_js,
            js_hash,
            default_shutdown_time,
            pending_command,
            last_seen,
            last_status,
            current_url
        FROM kiosks
        WHERE id = ?
        """,
        [kiosk_id],
    )
    rows = _rows_to_dicts(rs)
    return rows[0] if rows else None


async def get_shutdown_time_today(
    client: libsql_client.Client,
    kiosk_id: str,
    default_shutdown_time: str,
    today_str: str | None = None,
) -> str:
    """Resolve today's shutdown time: kiosk-specific override > global override > kiosk default."""
    date_str = today_str or get_today_date_str()

    rs = await client.execute(
        """
        SELECT shutdown_time, kiosk_id
        FROM schedule_overrides
        WHERE override_date = ?
          AND (kiosk_id = ? OR kiosk_id IS NULL)
        ORDER BY
            CASE WHEN kiosk_id IS NOT NULL THEN 0 ELSE 1 END,
            id DESC
        LIMIT 1
        """,
        [date_str, kiosk_id],
    )
    rows = _rows_to_dicts(rs)
    if rows:
        return rows[0]["shutdown_time"]
    return default_shutdown_time or DEFAULT_SHUTDOWN_TIME


async def record_heartbeat_and_pop_command(
    client: libsql_client.Client,
    kiosk_id: str,
    status: str,
    current_url: str,
) -> dict[str, Any]:
    """
    Update a kiosk's heartbeat metadata (auto-registering new kiosks on first check-in),
    atomically clear any pending_command so it is delivered only once, and return the
    config/command payload needed for the heartbeat response.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    kiosk = await get_kiosk(client, kiosk_id)

    if kiosk is None:
        await client.execute(
            """
            INSERT INTO kiosks (
                id,
                name,
                target_url,
                custom_js,
                js_hash,
                default_shutdown_time,
                pending_command,
                last_seen,
                last_status,
                current_url
            )
            VALUES (?, ?, '', NULL, NULL, ?, NULL, ?, ?, ?)
            """,
            [kiosk_id, kiosk_id, DEFAULT_SHUTDOWN_TIME, now_iso, status, current_url],
        )
        target_url = ""
        js_hash = None
        default_shutdown = DEFAULT_SHUTDOWN_TIME
        command = None
    else:
        target_url = kiosk["target_url"] or ""
        js_hash = kiosk["js_hash"]
        default_shutdown = kiosk["default_shutdown_time"] or DEFAULT_SHUTDOWN_TIME
        command = kiosk["pending_command"]

        await client.execute(
            """
            UPDATE kiosks
            SET last_seen = ?,
                last_status = ?,
                current_url = ?,
                pending_command = NULL
            WHERE id = ?
            """,
            [now_iso, status, current_url, kiosk_id],
        )

    shutdown_time_today = await get_shutdown_time_today(
        client=client,
        kiosk_id=kiosk_id,
        default_shutdown_time=default_shutdown,
    )

    return {
        "target_url": target_url,
        "js_hash": js_hash,
        "shutdown_time_today": shutdown_time_today,
        "command": command,
    }


async def list_kiosks(client: libsql_client.Client) -> list[dict[str, Any]]:
    """Return all kiosks ordered by display name then ID."""
    rs = await client.execute(
        """
        SELECT
            id,
            name,
            target_url,
            custom_js,
            js_hash,
            default_shutdown_time,
            pending_command,
            last_seen,
            last_status,
            current_url
        FROM kiosks
        ORDER BY LOWER(name) ASC, id ASC
        """
    )
    return _rows_to_dicts(rs)


async def create_kiosk(
    client: libsql_client.Client,
    kiosk_id: str,
    name: str,
    target_url: str,
    default_shutdown_time: str,
    custom_js: str | None = None,
) -> None:
    """Create a new kiosk entry."""
    clean_js = custom_js if (custom_js and custom_js.strip()) else None
    js_hash = compute_js_hash(clean_js)
    await client.execute(
        """
        INSERT INTO kiosks (
            id,
            name,
            target_url,
            custom_js,
            js_hash,
            default_shutdown_time
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            kiosk_id,
            name or kiosk_id,
            target_url,
            clean_js,
            js_hash,
            default_shutdown_time or DEFAULT_SHUTDOWN_TIME,
        ],
    )


async def update_kiosk(
    client: libsql_client.Client,
    kiosk_id: str,
    name: str,
    target_url: str,
    default_shutdown_time: str,
    custom_js: str | None,
) -> bool:
    """Update a kiosk's editable fields and recalculate js_hash."""
    existing = await get_kiosk(client, kiosk_id)
    if existing is None:
        return False

    clean_js = custom_js if (custom_js and custom_js.strip()) else None
    js_hash = compute_js_hash(clean_js)

    await client.execute(
        """
        UPDATE kiosks
        SET name = ?,
            target_url = ?,
            default_shutdown_time = ?,
            custom_js = ?,
            js_hash = ?
        WHERE id = ?
        """,
        [
            name or kiosk_id,
            target_url,
            default_shutdown_time or DEFAULT_SHUTDOWN_TIME,
            clean_js,
            js_hash,
            kiosk_id,
        ],
    )
    return True


async def queue_command(
    client: libsql_client.Client,
    kiosk_id: str,
    command: str,
) -> bool:
    """Queue a one-shot command (reload, reboot, shutdown) for a kiosk."""
    if command not in VALID_COMMANDS:
        raise ValueError(f"Invalid command: {command}")

    existing = await get_kiosk(client, kiosk_id)
    if existing is None:
        return False

    await client.execute(
        """
        UPDATE kiosks
        SET pending_command = ?
        WHERE id = ?
        """,
        [command, kiosk_id],
    )
    return True


async def delete_kiosk(client: libsql_client.Client, kiosk_id: str) -> None:
    """Delete a kiosk and any schedule overrides scoped specifically to it."""
    await client.execute("DELETE FROM schedule_overrides WHERE kiosk_id = ?", [kiosk_id])
    await client.execute("DELETE FROM kiosks WHERE id = ?", [kiosk_id])


async def get_today_overrides_map(
    client: libsql_client.Client,
    today_str: str | None = None,
) -> tuple[str | None, dict[str, str]]:
    """
    Fetch today's schedule overrides in a single query.
    Returns (global_override_time_or_None, {kiosk_id: override_time}).
    """
    date_str = today_str or get_today_date_str()
    rs = await client.execute(
        """
        SELECT id, kiosk_id, shutdown_time
        FROM schedule_overrides
        WHERE override_date = ?
        ORDER BY id DESC
        """,
        [date_str],
    )
    global_override: str | None = None
    per_kiosk: dict[str, str] = {}
    for row in _rows_to_dicts(rs):
        kid = row["kiosk_id"]
        if kid is None:
            if global_override is None:
                global_override = row["shutdown_time"]
        elif kid not in per_kiosk:
            per_kiosk[kid] = row["shutdown_time"]
    return global_override, per_kiosk


async def list_schedule_overrides(client: libsql_client.Client) -> list[dict[str, Any]]:
    """Return all schedule overrides ordered by date ascending."""
    rs = await client.execute(
        """
        SELECT id, override_date, shutdown_time, kiosk_id
        FROM schedule_overrides
        ORDER BY override_date ASC, id DESC
        """
    )
    return _rows_to_dicts(rs)


async def add_schedule_override(
    client: libsql_client.Client,
    override_date: str,
    shutdown_time: str,
    kiosk_id: str | None = None,
) -> None:
    """Insert a date-specific shutdown override (NULL kiosk_id applies to all kiosks)."""
    clean_kiosk_id = kiosk_id.strip() if kiosk_id and kiosk_id.strip() else None
    await client.execute(
        """
        INSERT INTO schedule_overrides (override_date, shutdown_time, kiosk_id)
        VALUES (?, ?, ?)
        """,
        [override_date.strip(), shutdown_time.strip(), clean_kiosk_id],
    )


async def delete_schedule_override(client: libsql_client.Client, override_id: int) -> None:
    """Delete a schedule override by ID."""
    await client.execute("DELETE FROM schedule_overrides WHERE id = ?", [override_id])

