"""Database access layer for Kiosk Manager (Turso / libSQL)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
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
DEFAULT_INACTIVITY_RELOAD_MINUTES = 10
DEFAULT_ZOOM_RESET_SECONDS = 30
VALID_COMMANDS = frozenset({"reload", "reboot", "shutdown", "update"})
COMMAND_TTL = timedelta(minutes=10)
FLEET_COMMAND_ONLINE_WINDOW = timedelta(minutes=5)
WEEKDAY_KEYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
FIRST_WED_KEY = "first_wed"
ALL_SCHEDULE_KEYS: tuple[str, ...] = (*WEEKDAY_KEYS, FIRST_WED_KEY)
WEEKDAY_LABELS: dict[str, str] = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
    FIRST_WED_KEY: "1st Wed of Month",
}
LOCAL_FALLBACK_DB_URL = f"file:{(_SERVER_DIR / 'local_kiosk.db').as_posix()}"


def compute_js_hash(custom_js: str | None) -> str | None:
    """Return the first 12 hex chars of SHA-256 for custom_js, or None if empty."""
    if not custom_js or not custom_js.strip():
        return None
    return hashlib.sha256(custom_js.encode("utf-8")).hexdigest()[:12]


def get_local_now() -> datetime:
    """Return current datetime in the configured TZ env var (or system local time)."""
    tz_name = os.getenv("TZ", "").strip()
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except ZoneInfoNotFoundError:
            logger.warning("Invalid TZ '%s'; falling back to system local time.", tz_name)
    return datetime.now()


def get_today_date_str() -> str:
    """Return today's date as YYYY-MM-DD in the configured timezone."""
    return get_local_now().strftime("%Y-%m-%d")


def get_today_weekday_key() -> str:
    """Return today's weekday key ('mon'..'sun') in the configured timezone."""
    return WEEKDAY_KEYS[get_local_now().weekday()]


def is_first_wednesday(dt: datetime | None = None) -> bool:
    """Return True if dt (or today in configured TZ) is the 1st Wednesday of the month."""
    current = dt or get_local_now()
    return current.weekday() == 2 and 1 <= current.day <= 7


def parse_weekly_schedule(raw: str | None) -> dict[str, str]:
    """Parse a JSON weekly schedule string into a clean {schedule_key: 'HH:MM'} dict."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str] = {}
    for day in ALL_SCHEDULE_KEYS:
        val = data.get(day)
        if isinstance(val, str) and val.strip():
            result[day] = val.strip()
    return result


def serialize_weekly_schedule(schedule: dict[str, str | None] | None) -> str | None:
    """Serialize a {schedule_key: 'HH:MM'} dict to compact JSON, or None if all empty."""
    if not schedule:
        return None
    cleaned = {
        day: val.strip()
        for day in ALL_SCHEDULE_KEYS
        if isinstance((val := schedule.get(day)), str) and val.strip()
    }
    return json.dumps(cleaned) if cleaned else None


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


def is_command_expired(command_at: str | None, now: datetime | None = None) -> bool:
    """Return True if a queued command timestamp is older than COMMAND_TTL."""
    if not command_at:
        return False
    try:
        queued_dt = datetime.fromisoformat(command_at)
        if queued_dt.tzinfo is None:
            queued_dt = queued_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    ref = now or datetime.now(timezone.utc)
    return (ref - queued_dt) > COMMAND_TTL


def _rows_to_dicts(result_set: libsql_client.ResultSet) -> list[dict[str, Any]]:
    """Convert a libsql ResultSet into a list of plain dictionaries."""
    columns = list(result_set.columns)
    return [dict(zip(columns, row)) for row in result_set.rows]


async def init_db(client: libsql_client.Client) -> None:
    """Create required tables/columns/indexes and seed default weekly shutdown times."""
    await client.batch(
        [
            """
            CREATE TABLE IF NOT EXISTS kiosks (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                target_url TEXT NOT NULL DEFAULT '',
                custom_js TEXT,
                js_hash TEXT,
                default_shutdown_time TEXT NOT NULL DEFAULT '21:00',
                weekly_shutdown_schedule TEXT,
                disable_escape_gestures INTEGER NOT NULL DEFAULT 1,
                disable_pinch_zoom INTEGER NOT NULL DEFAULT 1,
                zoom_reset_seconds INTEGER NOT NULL DEFAULT 30,
                inactivity_reload_minutes INTEGER NOT NULL DEFAULT 10,
                pending_command TEXT,
                pending_command_at TEXT,
                last_seen TEXT,
                last_status TEXT,
                current_url TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS weekly_defaults (
                day_of_week TEXT PRIMARY KEY,
                shutdown_time TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS schedule_overrides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                override_date TEXT NOT NULL,
                shutdown_time TEXT NOT NULL,
                kiosk_id TEXT
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_schedule_overrides_date_kiosk
            ON schedule_overrides (override_date, kiosk_id)
            """,
            *[
                (
                    """
                    INSERT OR IGNORE INTO weekly_defaults (day_of_week, shutdown_time)
                    VALUES (?, ?)
                    """,
                    [day, DEFAULT_SHUTDOWN_TIME],
                )
                for day in WEEKDAY_KEYS
            ],
        ]
    )

    # Idempotent upgrades for existing Turso databases created before new columns.
    pragma_rs = await client.execute("PRAGMA table_info(kiosks)")
    existing_cols = {row["name"] for row in _rows_to_dicts(pragma_rs)}
    alter_stmts: list[str] = []
    if "weekly_shutdown_schedule" not in existing_cols:
        alter_stmts.append("ALTER TABLE kiosks ADD COLUMN weekly_shutdown_schedule TEXT")
    if "pending_command_at" not in existing_cols:
        alter_stmts.append("ALTER TABLE kiosks ADD COLUMN pending_command_at TEXT")
    if "disable_escape_gestures" not in existing_cols:
        alter_stmts.append(
            "ALTER TABLE kiosks ADD COLUMN disable_escape_gestures INTEGER NOT NULL DEFAULT 1"
        )
    if "disable_pinch_zoom" not in existing_cols:
        alter_stmts.append(
            "ALTER TABLE kiosks ADD COLUMN disable_pinch_zoom INTEGER NOT NULL DEFAULT 1"
        )
    if "inactivity_reload_minutes" not in existing_cols:
        alter_stmts.append(
            "ALTER TABLE kiosks ADD COLUMN inactivity_reload_minutes INTEGER NOT NULL DEFAULT 10"
        )
    if "zoom_reset_seconds" not in existing_cols:
        alter_stmts.append(
            "ALTER TABLE kiosks ADD COLUMN zoom_reset_seconds INTEGER NOT NULL DEFAULT 30"
        )
    if alter_stmts:
        await client.batch(alter_stmts)


async def get_weekly_defaults(client: libsql_client.Client) -> dict[str, str]:
    """Return the fleet-wide default shutdown times ('mon'..'sun', plus optional 'first_wed')."""
    rs = await client.execute("SELECT day_of_week, shutdown_time FROM weekly_defaults")
    defaults: dict[str, str] = {day: DEFAULT_SHUTDOWN_TIME for day in WEEKDAY_KEYS}
    defaults[FIRST_WED_KEY] = ""
    for row in _rows_to_dicts(rs):
        day = row["day_of_week"]
        if day in defaults and row["shutdown_time"]:
            defaults[day] = row["shutdown_time"]
    return defaults


async def save_weekly_defaults(client: libsql_client.Client, schedule: dict[str, str]) -> None:
    """Upsert fleet-wide default shutdown times for Mon-Sun and optional 1st Wednesday."""
    statements: list[tuple[str, list[Any]]] = []
    for day in WEEKDAY_KEYS:
        time_val = (schedule.get(day) or DEFAULT_SHUTDOWN_TIME).strip()
        statements.append(
            (
                """
                INSERT INTO weekly_defaults (day_of_week, shutdown_time)
                VALUES (?, ?)
                ON CONFLICT(day_of_week) DO UPDATE SET shutdown_time = excluded.shutdown_time
                """,
                [day, time_val],
            )
        )

    first_wed_val = (schedule.get(FIRST_WED_KEY) or "").strip()
    if first_wed_val:
        statements.append(
            (
                """
                INSERT INTO weekly_defaults (day_of_week, shutdown_time)
                VALUES (?, ?)
                ON CONFLICT(day_of_week) DO UPDATE SET shutdown_time = excluded.shutdown_time
                """,
                [FIRST_WED_KEY, first_wed_val],
            )
        )
    else:
        statements.append(
            (
                "DELETE FROM weekly_defaults WHERE day_of_week = ?",
                [FIRST_WED_KEY],
            )
        )

    await client.batch(statements)


def resolve_shutdown_time(
    kiosk: dict[str, Any],
    weekday_key: str,
    weekly_defaults: dict[str, str],
    global_override: str | None,
    per_kiosk_overrides: dict[str, str],
    first_wednesday_today: bool = False,
) -> tuple[str, str]:
    """
    Resolve today's shutdown time and its source label.
    Priority:
      1. Kiosk-specific date override
      2. Fleet-wide date override
      3. Kiosk-specific 1st Wednesday schedule (if today is 1st Wednesday)
      4. Fleet-wide 1st Wednesday default (if today is 1st Wednesday)
      5. Kiosk-specific weekday schedule
      6. Fleet-wide weekday default
      7. Legacy kiosk default_shutdown_time / 21:00
    """
    kiosk_id = kiosk["id"]
    if kiosk_id in per_kiosk_overrides:
        return per_kiosk_overrides[kiosk_id], "date_override"
    if global_override is not None:
        return global_override, "date_override"

    kiosk_weekly = parse_weekly_schedule(kiosk.get("weekly_shutdown_schedule"))
    if first_wednesday_today:
        if FIRST_WED_KEY in kiosk_weekly:
            return kiosk_weekly[FIRST_WED_KEY], "kiosk_first_wed"
        if weekly_defaults.get(FIRST_WED_KEY):
            return weekly_defaults[FIRST_WED_KEY], "fleet_first_wed"

    if weekday_key in kiosk_weekly:
        return kiosk_weekly[weekday_key], "kiosk_weekly"

    if weekday_key in weekly_defaults:
        return weekly_defaults[weekday_key], "fleet_weekly"

    return kiosk.get("default_shutdown_time") or DEFAULT_SHUTDOWN_TIME, "default"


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
            weekly_shutdown_schedule,
            disable_escape_gestures,
            disable_pinch_zoom,
            zoom_reset_seconds,
            inactivity_reload_minutes,
            pending_command,
            pending_command_at,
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
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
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
                weekly_shutdown_schedule,
                pending_command,
                pending_command_at,
                last_seen,
                last_status,
                current_url
            )
            VALUES (?, ?, '', NULL, NULL, ?, NULL, NULL, NULL, ?, ?, ?)
            """,
            [kiosk_id, kiosk_id, DEFAULT_SHUTDOWN_TIME, now_iso, status, current_url],
        )
        kiosk = {
            "id": kiosk_id,
            "target_url": "",
            "js_hash": None,
            "default_shutdown_time": DEFAULT_SHUTDOWN_TIME,
            "weekly_shutdown_schedule": None,
            "disable_escape_gestures": 1,
            "disable_pinch_zoom": 1,
            "zoom_reset_seconds": DEFAULT_ZOOM_RESET_SECONDS,
            "inactivity_reload_minutes": DEFAULT_INACTIVITY_RELOAD_MINUTES,
            "pending_command": None,
            "pending_command_at": None,
        }
        command = None
    else:
        raw_command = kiosk["pending_command"]
        raw_command_at = kiosk.get("pending_command_at")
        if raw_command is None:
            command = None
            await client.execute(
                """
                UPDATE kiosks
                SET last_seen = ?,
                    last_status = ?,
                    current_url = ?
                WHERE id = ?
                """,
                [now_iso, status, current_url, kiosk_id],
            )
        else:
            command = None if is_command_expired(raw_command_at, now=now_dt) else raw_command
            expected_at = raw_command_at or ""
            await client.execute(
                """
                UPDATE kiosks
                SET last_seen = ?,
                    last_status = ?,
                    current_url = ?,
                    pending_command = CASE
                        WHEN pending_command = ? AND COALESCE(pending_command_at, '') = ? THEN NULL
                        ELSE pending_command
                    END,
                    pending_command_at = CASE
                        WHEN pending_command = ? AND COALESCE(pending_command_at, '') = ? THEN NULL
                        ELSE pending_command_at
                    END
                WHERE id = ?
                """,
                [
                    now_iso,
                    status,
                    current_url,
                    raw_command,
                    expected_at,
                    raw_command,
                    expected_at,
                    kiosk_id,
                ],
            )

    today_str = get_today_date_str()
    weekday_key = get_today_weekday_key()
    weekly_defaults = await get_weekly_defaults(client)
    global_override, per_kiosk_overrides = await get_today_overrides_map(client, today_str)
    shutdown_time_today, _source = resolve_shutdown_time(
        kiosk=kiosk,
        weekday_key=weekday_key,
        weekly_defaults=weekly_defaults,
        global_override=global_override,
        per_kiosk_overrides=per_kiosk_overrides,
        first_wednesday_today=is_first_wednesday(),
    )

    raw_escape = kiosk.get("disable_escape_gestures")
    raw_pinch = kiosk.get("disable_pinch_zoom")
    raw_zoom_reset = kiosk.get("zoom_reset_seconds")
    raw_inactivity = kiosk.get("inactivity_reload_minutes")
    return {
        "target_url": kiosk.get("target_url") or "",
        "js_hash": kiosk.get("js_hash"),
        "shutdown_time_today": shutdown_time_today,
        "command": command,
        "disable_escape_gestures": True if raw_escape is None else bool(raw_escape),
        "disable_pinch_zoom": True if raw_pinch is None else bool(raw_pinch),
        "zoom_reset_seconds": (
            DEFAULT_ZOOM_RESET_SECONDS if raw_zoom_reset is None else max(0, int(raw_zoom_reset))
        ),
        "inactivity_reload_minutes": (
            DEFAULT_INACTIVITY_RELOAD_MINUTES if raw_inactivity is None else max(0, int(raw_inactivity))
        ),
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
            weekly_shutdown_schedule,
            disable_escape_gestures,
            disable_pinch_zoom,
            zoom_reset_seconds,
            inactivity_reload_minutes,
            pending_command,
            pending_command_at,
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
    default_shutdown_time: str = DEFAULT_SHUTDOWN_TIME,
    custom_js: str | None = None,
    weekly_schedule: dict[str, str | None] | None = None,
    disable_escape_gestures: bool = True,
    disable_pinch_zoom: bool = True,
    zoom_reset_seconds: int = DEFAULT_ZOOM_RESET_SECONDS,
    inactivity_reload_minutes: int = DEFAULT_INACTIVITY_RELOAD_MINUTES,
) -> None:
    """Create a new kiosk entry."""
    clean_js = custom_js if (custom_js and custom_js.strip()) else None
    js_hash = compute_js_hash(clean_js)
    weekly_json = serialize_weekly_schedule(weekly_schedule)
    await client.execute(
        """
        INSERT INTO kiosks (
            id,
            name,
            target_url,
            custom_js,
            js_hash,
            default_shutdown_time,
            weekly_shutdown_schedule,
            disable_escape_gestures,
            disable_pinch_zoom,
            zoom_reset_seconds,
            inactivity_reload_minutes
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            kiosk_id,
            name or kiosk_id,
            target_url,
            clean_js,
            js_hash,
            default_shutdown_time or DEFAULT_SHUTDOWN_TIME,
            weekly_json,
            int(bool(disable_escape_gestures)),
            int(bool(disable_pinch_zoom)),
            max(0, int(zoom_reset_seconds)),
            max(0, int(inactivity_reload_minutes)),
        ],
    )


async def update_kiosk(
    client: libsql_client.Client,
    kiosk_id: str,
    name: str,
    target_url: str,
    default_shutdown_time: str,
    custom_js: str | None,
    weekly_schedule: dict[str, str | None] | None = None,
    disable_escape_gestures: bool = True,
    disable_pinch_zoom: bool = True,
    zoom_reset_seconds: int = DEFAULT_ZOOM_RESET_SECONDS,
    inactivity_reload_minutes: int = DEFAULT_INACTIVITY_RELOAD_MINUTES,
) -> bool:
    """Update a kiosk's editable fields, weekly schedule overrides, and recalculate js_hash."""
    existing = await get_kiosk(client, kiosk_id)
    if existing is None:
        return False

    clean_js = custom_js if (custom_js and custom_js.strip()) else None
    js_hash = compute_js_hash(clean_js)
    weekly_json = serialize_weekly_schedule(weekly_schedule)

    await client.execute(
        """
        UPDATE kiosks
        SET name = ?,
            target_url = ?,
            default_shutdown_time = ?,
            weekly_shutdown_schedule = ?,
            custom_js = ?,
            js_hash = ?,
            disable_escape_gestures = ?,
            disable_pinch_zoom = ?,
            zoom_reset_seconds = ?,
            inactivity_reload_minutes = ?
        WHERE id = ?
        """,
        [
            name or kiosk_id,
            target_url,
            default_shutdown_time or DEFAULT_SHUTDOWN_TIME,
            weekly_json,
            clean_js,
            js_hash,
            int(bool(disable_escape_gestures)),
            int(bool(disable_pinch_zoom)),
            max(0, int(zoom_reset_seconds)),
            max(0, int(inactivity_reload_minutes)),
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

    now_iso = datetime.now(timezone.utc).isoformat()
    await client.execute(
        """
        UPDATE kiosks
        SET pending_command = ?,
            pending_command_at = ?
        WHERE id = ?
        """,
        [command, now_iso, kiosk_id],
    )
    return True


async def queue_command_all(client: libsql_client.Client, command: str) -> int:
    """Queue a one-shot command (reload, reboot, shutdown) for all recently online kiosks."""
    if command not in VALID_COMMANDS:
        raise ValueError(f"Invalid command: {command}")

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    cutoff_iso = (now_dt - FLEET_COMMAND_ONLINE_WINDOW).isoformat()
    rs = await client.execute(
        """
        UPDATE kiosks
        SET pending_command = ?,
            pending_command_at = ?
        WHERE last_seen IS NOT NULL
          AND last_seen >= ?
        """,
        [command, now_iso, cutoff_iso],
    )
    return int(rs.rows_affected or 0)


async def delete_kiosk(client: libsql_client.Client, kiosk_id: str) -> None:
    """Delete a kiosk and any schedule overrides scoped specifically to it."""
    await client.execute("DELETE FROM schedule_overrides WHERE kiosk_id = ?", [kiosk_id])
    await client.execute("DELETE FROM kiosks WHERE id = ?", [kiosk_id])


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
