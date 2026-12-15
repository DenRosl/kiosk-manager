"""FastAPI central server for Kiosk Manager."""

from __future__ import annotations

import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from database import (
    ALL_SCHEDULE_KEYS,
    DEFAULT_INACTIVITY_RELOAD_MINUTES,
    DEFAULT_SHUTDOWN_TIME,
    DEFAULT_ZOOM_RESET_SECONDS,
    FIRST_WED_KEY,
    VALID_COMMANDS,
    WEEKDAY_KEYS,
    WEEKDAY_LABELS,
    add_schedule_override,
    create_kiosk,
    delete_kiosk,
    delete_schedule_override,
    get_client,
    get_kiosk,
    get_today_date_str,
    get_today_overrides_map,
    get_today_weekday_key,
    get_weekly_defaults,
    init_db,
    is_command_expired,
    is_first_wednesday,
    list_kiosks,
    list_schedule_overrides,
    parse_weekly_schedule,
    queue_command,
    queue_command_all,
    record_heartbeat_and_pop_command,
    resolve_shutdown_time,
    save_weekly_defaults,
    update_kiosk,
)

# Load .env from project root (parent of server/) and server/ if present.
_SERVER_DIR = Path(__file__).resolve().parent
load_dotenv(_SERVER_DIR.parent / ".env")
load_dotenv(_SERVER_DIR / ".env")

ONLINE_THRESHOLD = timedelta(minutes=3)
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

templates = Jinja2Templates(directory=str(_SERVER_DIR / "templates"))
basic_auth = HTTPBasic()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize Turso/libSQL client and schema on startup, close cleanly on shutdown."""
    client = get_client()
    await init_db(client)
    app.state.db = client
    try:
        yield
    finally:
        await client.close()


app = FastAPI(
    title="Kiosk Manager",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Authentication Dependencies
# ---------------------------------------------------------------------------


def verify_agent_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """Validate the X-API-Key header against AGENT_API_KEY."""
    expected_key = os.getenv("AGENT_API_KEY", "").strip()
    if not expected_key:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server misconfiguration: AGENT_API_KEY is not set.",
        )
    if not x_api_key or not secrets.compare_digest(x_api_key, expected_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


def _parse_dashboard_users(raw: str) -> dict[str, str]:
    """Parse comma-separated 'username:password' pairs from DASHBOARD_USERS."""
    users: dict[str, str] = {}
    for entry in raw.split(","):
        item = entry.strip()
        if not item or ":" not in item:
            continue
        username, password = item.split(":", 1)
        clean_user = username.strip().lower()
        clean_pass = password.strip()
        if clean_user and clean_pass:
            users[clean_user] = clean_pass
    return users


def verify_admin_auth(
    credentials: HTTPBasicCredentials = Depends(basic_auth),
) -> str:
    """
    Protect the web dashboard with HTTP Basic Auth.

    Supports:
    - DASHBOARD_USERS="alice:pw1,bob:pw2" (individual username:password pairs)
    - ADMIN_PASSWORD (fallback; accepts any username if DASHBOARD_USERS is unset,
      or username 'admin' when DASHBOARD_USERS is set)
    """
    expected_admin_pw = os.getenv("ADMIN_PASSWORD", "").strip()
    dashboard_users = _parse_dashboard_users(os.getenv("DASHBOARD_USERS", ""))

    if not expected_admin_pw and not dashboard_users:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server misconfiguration: set ADMIN_PASSWORD and/or DASHBOARD_USERS.",
        )

    req_user = credentials.username.strip()
    req_user_lower = req_user.lower()
    req_pass = credentials.password

    if dashboard_users:
        if req_user_lower in dashboard_users and secrets.compare_digest(
            req_pass, dashboard_users[req_user_lower]
        ):
            return req_user
        if (
            expected_admin_pw
            and req_user_lower == "admin"
            and "admin" not in dashboard_users
            and secrets.compare_digest(req_pass, expected_admin_pw)
        ):
            return "admin"
    elif expected_admin_pw and secrets.compare_digest(req_pass, expected_admin_pw):
        return req_user or "admin"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials.",
        headers={"WWW-Authenticate": 'Basic realm="Kiosk Manager"'},
    )


# ---------------------------------------------------------------------------
# View Helpers
# ---------------------------------------------------------------------------


def _format_last_seen(last_seen: str | None) -> tuple[bool, str]:
    """Return (is_online, human_readable_last_seen) based on 3-minute online threshold."""
    if not last_seen:
        return False, "Never checked in"

    try:
        seen_dt = datetime.fromisoformat(last_seen)
        if seen_dt.tzinfo is None:
            seen_dt = seen_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False, last_seen

    now = datetime.now(timezone.utc)
    delta = now - seen_dt
    is_online = delta < ONLINE_THRESHOLD

    seconds = max(0, int(delta.total_seconds()))
    if seconds < 60:
        label = f"{seconds}s ago"
    elif seconds < 3600:
        label = f"{seconds // 60}m ago"
    elif seconds < 86400:
        label = f"{seconds // 3600}h ago"
    else:
        label = f"{seconds // 86400}d ago"

    return is_online, label


async def _build_kiosks_context(client) -> dict[str, Any]:
    """Build template context for the kiosk overview table."""
    today_date = get_today_date_str()
    today_weekday = get_today_weekday_key()
    first_wed_today = is_first_wednesday()
    raw_kiosks = await list_kiosks(client)
    weekly_defaults = await get_weekly_defaults(client)
    global_override, per_kiosk_overrides = await get_today_overrides_map(client, today_date)

    enriched: list[dict[str, Any]] = []
    online_count = 0

    for k in raw_kiosks:
        is_online, last_seen_display = _format_last_seen(k.get("last_seen"))
        if is_online:
            online_count += 1

        shutdown_today, shutdown_source = resolve_shutdown_time(
            kiosk=k,
            weekday_key=today_weekday,
            weekly_defaults=weekly_defaults,
            global_override=global_override,
            per_kiosk_overrides=per_kiosk_overrides,
            first_wednesday_today=first_wed_today,
        )

        pending_command = k.get("pending_command")
        if pending_command and is_command_expired(k.get("pending_command_at")):
            pending_command = None

        enriched.append(
            {
                **k,
                "pending_command": pending_command,
                "is_online": is_online,
                "last_seen_display": last_seen_display,
                "shutdown_time_today": shutdown_today,
                "shutdown_source": shutdown_source,
            }
        )

    return {
        "kiosks": enriched,
        "online_count": online_count,
        "offline_count": len(enriched) - online_count,
        "today_date": today_date,
        "today_weekday": today_weekday,
        "today_weekday_label": WEEKDAY_LABELS[today_weekday],
        "first_wed_today": first_wed_today,
        "weekly_defaults": weekly_defaults,
        "weekday_keys": WEEKDAY_KEYS,
        "weekday_labels": WEEKDAY_LABELS,
    }


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


# ---------------------------------------------------------------------------
# Agent API Models & Endpoints
# ---------------------------------------------------------------------------


class HeartbeatRequest(BaseModel):
    kiosk_id: str = Field(..., min_length=1, max_length=128)
    status: str = Field(default="ok", max_length=64)
    current_url: str = Field(default="", max_length=2048)
    current_js_hash: str | None = Field(default=None, max_length=64)


class HeartbeatResponse(BaseModel):
    target_url: str
    js_hash: str | None
    shutdown_time_today: str
    command: str | None
    disable_escape_gestures: bool = True
    disable_pinch_zoom: bool = True
    zoom_reset_seconds: int = DEFAULT_ZOOM_RESET_SECONDS
    inactivity_reload_minutes: int = DEFAULT_INACTIVITY_RELOAD_MINUTES


class ScriptResponse(BaseModel):
    js_hash: str | None
    custom_js: str | None


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Health check endpoint for Render."""
    return {"status": "ok"}


@app.post(
    "/api/heartbeat",
    response_model=HeartbeatResponse,
    dependencies=[Depends(verify_agent_api_key)],
)
async def agent_heartbeat(
    payload: HeartbeatRequest,
    request: Request,
) -> HeartbeatResponse:
    """
    Receive a kiosk heartbeat every 60 seconds, persist status/last_seen,
    pop any pending command, and return target config without custom_js.
    """
    result = await record_heartbeat_and_pop_command(
        client=request.app.state.db,
        kiosk_id=payload.kiosk_id.strip(),
        status=payload.status.strip() or "ok",
        current_url=payload.current_url.strip(),
    )
    return HeartbeatResponse(**result)


@app.get(
    "/api/kiosks/{kiosk_id}/script",
    response_model=ScriptResponse,
    dependencies=[Depends(verify_agent_api_key)],
)
async def get_kiosk_script(
    kiosk_id: str,
    request: Request,
) -> ScriptResponse:
    """Return custom_js and js_hash for a kiosk when its local hash is outdated."""
    kiosk = await get_kiosk(request.app.state.db, kiosk_id.strip())
    if kiosk is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Kiosk '{kiosk_id}' not found.",
        )
    return ScriptResponse(
        js_hash=kiosk["js_hash"],
        custom_js=kiosk["custom_js"],
    )


# ---------------------------------------------------------------------------
# Web Dashboard Endpoints (HTTP Basic Auth)
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(verify_admin_auth)])
async def dashboard(
    request: Request,
    message: str | None = None,
    error: str | None = None,
):
    """Render the main Kiosk Manager dashboard."""
    client = request.app.state.db
    context = await _build_kiosks_context(client)
    context["overrides"] = await list_schedule_overrides(client)
    context["message"] = message
    context["error"] = error
    return templates.TemplateResponse(request, "dashboard.html", context)


@app.get(
    "/partials/kiosks",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_admin_auth)],
)
async def kiosks_table_partial(request: Request):
    """HTMX partial returning the refreshed kiosk overview table."""
    context = await _build_kiosks_context(request.app.state.db)
    return templates.TemplateResponse(request, "partials/kiosks_table.html", context)


@app.post("/weekly-schedule", dependencies=[Depends(verify_admin_auth)])
async def update_weekly_schedule_route(request: Request):
    """Save the fleet-wide default shutdown times (Mon-Sun + optional 1st Wednesday)."""
    form = await request.form()
    schedule: dict[str, str] = {}
    for day in WEEKDAY_KEYS:
        val = str(form.get(day, "")).strip()
        if not _TIME_RE.match(val):
            return RedirectResponse(
                url=f"/?error={quote_plus(f'Invalid time for {WEEKDAY_LABELS[day]} (use 24-hour HH:MM).')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        schedule[day] = val

    first_wed_val = str(form.get(FIRST_WED_KEY, "")).strip()
    if first_wed_val and not _TIME_RE.match(first_wed_val):
        return RedirectResponse(
            url=f"/?error={quote_plus('Invalid time for 1st Wed of Month (use 24-hour HH:MM).')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    schedule[FIRST_WED_KEY] = first_wed_val

    await save_weekly_defaults(request.app.state.db, schedule)
    return RedirectResponse(
        url=f"/?message={quote_plus('Saved weekly default shutdown schedule.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/kiosks", dependencies=[Depends(verify_admin_auth)])
async def add_kiosk_route(
    request: Request,
    kiosk_id: str = Form(...),
    name: str = Form(...),
    target_url: str = Form(""),
):
    """Create a new kiosk from the dashboard (inherits fleet weekly schedule by default)."""
    clean_id = kiosk_id.strip()
    clean_name = name.strip()
    clean_url = target_url.strip()

    if not _SLUG_RE.match(clean_id):
        return RedirectResponse(
            url=f"/?error={quote_plus('Kiosk ID must contain only letters, numbers, dashes, or underscores.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    client = request.app.state.db
    if await get_kiosk(client, clean_id) is not None:
        return RedirectResponse(
            url=f"/?error={quote_plus(f'Kiosk ID {clean_id!r} already exists.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    await create_kiosk(
        client=client,
        kiosk_id=clean_id,
        name=clean_name or clean_id,
        target_url=clean_url,
    )
    return RedirectResponse(
        url=f"/?message={quote_plus(f'Added kiosk {clean_name or clean_id}.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.get(
    "/kiosks/{kiosk_id}/edit",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_admin_auth)],
)
async def edit_kiosk_page(
    kiosk_id: str,
    request: Request,
    error: str | None = None,
):
    """Render the edit form for a single kiosk."""
    client = request.app.state.db
    kiosk = await get_kiosk(client, kiosk_id.strip())
    if kiosk is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kiosk not found.")

    weekly_defaults = await get_weekly_defaults(client)
    kiosk_weekly = parse_weekly_schedule(kiosk.get("weekly_shutdown_schedule"))
    return templates.TemplateResponse(
        request,
        "edit_kiosk.html",
        {
            "kiosk": kiosk,
            "weekly_defaults": weekly_defaults,
            "kiosk_weekly": kiosk_weekly,
            "weekday_keys": WEEKDAY_KEYS,
            "weekday_labels": WEEKDAY_LABELS,
            "error": error,
        },
    )


@app.post("/kiosks/{kiosk_id}/edit", dependencies=[Depends(verify_admin_auth)])
async def save_kiosk_edits(kiosk_id: str, request: Request):
    """Persist kiosk edits, optional per-weekday shutdown times, and recomputed js_hash."""
    clean_id = kiosk_id.strip()
    form = await request.form()

    name = str(form.get("name", "")).strip() or clean_id
    target_url = str(form.get("target_url", "")).strip()
    custom_js = str(form.get("custom_js", ""))
    default_shutdown = str(form.get("default_shutdown_time", "")).strip() or DEFAULT_SHUTDOWN_TIME

    if not _TIME_RE.match(default_shutdown):
        return RedirectResponse(
            url=f"/kiosks/{clean_id}/edit?error={quote_plus('Fallback shutdown time must be in 24-hour HH:MM format.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    weekly_schedule: dict[str, str | None] = {}
    for day in ALL_SCHEDULE_KEYS:
        val = str(form.get(f"weekly_{day}", "")).strip()
        if val:
            if not _TIME_RE.match(val):
                return RedirectResponse(
                    url=f"/kiosks/{clean_id}/edit?error={quote_plus(f'Invalid {WEEKDAY_LABELS[day]} shutdown time (use HH:MM).')}",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
            weekly_schedule[day] = val

    disable_escape_gestures = str(form.get("disable_escape_gestures", "")).strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }
    disable_pinch_zoom = str(form.get("disable_pinch_zoom", "")).strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }

    raw_zoom_reset = str(form.get("zoom_reset_seconds", "")).strip()
    if raw_zoom_reset == "":
        zoom_reset_seconds = DEFAULT_ZOOM_RESET_SECONDS
    else:
        try:
            zoom_reset_seconds = int(raw_zoom_reset)
        except ValueError:
            return RedirectResponse(
                url=f"/kiosks/{clean_id}/edit?error={quote_plus('Zoom auto-reset delay must be a whole number of seconds (0 to disable).')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        if not (0 <= zoom_reset_seconds <= 3600):
            return RedirectResponse(
                url=f"/kiosks/{clean_id}/edit?error={quote_plus('Zoom auto-reset delay must be between 0 and 3600 seconds.')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

    raw_inactivity = str(form.get("inactivity_reload_minutes", "")).strip()
    if raw_inactivity == "":
        inactivity_reload_minutes = DEFAULT_INACTIVITY_RELOAD_MINUTES
    else:
        try:
            inactivity_reload_minutes = int(raw_inactivity)
        except ValueError:
            return RedirectResponse(
                url=f"/kiosks/{clean_id}/edit?error={quote_plus('Inactivity auto-reload must be a whole number of minutes (0 to disable).')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        if not (0 <= inactivity_reload_minutes <= 1440):
            return RedirectResponse(
                url=f"/kiosks/{clean_id}/edit?error={quote_plus('Inactivity auto-reload must be between 0 and 1440 minutes.')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

    updated = await update_kiosk(
        client=request.app.state.db,
        kiosk_id=clean_id,
        name=name,
        target_url=target_url,
        default_shutdown_time=default_shutdown,
        custom_js=custom_js,
        weekly_schedule=weekly_schedule,
        disable_escape_gestures=disable_escape_gestures,
        disable_pinch_zoom=disable_pinch_zoom,
        zoom_reset_seconds=zoom_reset_seconds,
        inactivity_reload_minutes=inactivity_reload_minutes,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kiosk not found.")

    return RedirectResponse(
        url=f"/?message={quote_plus(f'Saved changes for {name}.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post(
    "/kiosks/command-all/{command}",
    dependencies=[Depends(verify_admin_auth)],
)
async def trigger_all_kiosks_command(
    command: str,
    request: Request,
):
    """Queue a one-shot command (reload, reboot, shutdown) for all kiosks."""
    clean_cmd = command.strip().lower()
    if clean_cmd not in VALID_COMMANDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported command '{command}'.",
        )

    queued_count = await queue_command_all(request.app.state.db, clean_cmd)

    if _is_htmx(request):
        context = await _build_kiosks_context(request.app.state.db)
        return templates.TemplateResponse(request, "partials/kiosks_table.html", context)

    return RedirectResponse(
        url=f"/?message={quote_plus(f'Queued {clean_cmd} for {queued_count} online kiosk(s).')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post(
    "/kiosks/{kiosk_id}/command/{command}",
    dependencies=[Depends(verify_admin_auth)],
)
async def trigger_kiosk_command(
    kiosk_id: str,
    command: str,
    request: Request,
):
    """Queue a one-shot command (reload, reboot, shutdown) for a kiosk."""
    clean_cmd = command.strip().lower()
    if clean_cmd not in VALID_COMMANDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported command '{command}'.",
        )

    ok = await queue_command(request.app.state.db, kiosk_id.strip(), clean_cmd)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kiosk not found.")

    if _is_htmx(request):
        context = await _build_kiosks_context(request.app.state.db)
        return templates.TemplateResponse(request, "partials/kiosks_table.html", context)

    return RedirectResponse(
        url=f"/?message={quote_plus(f'Queued {clean_cmd} for {kiosk_id}.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/kiosks/{kiosk_id}/delete", dependencies=[Depends(verify_admin_auth)])
async def delete_kiosk_route(kiosk_id: str, request: Request):
    """Delete a kiosk and redirect back to the dashboard."""
    clean_id = kiosk_id.strip()
    await delete_kiosk(request.app.state.db, clean_id)
    return RedirectResponse(
        url=f"/?message={quote_plus(f'Deleted kiosk {clean_id}.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/overrides", dependencies=[Depends(verify_admin_auth)])
async def create_override_route(
    request: Request,
    override_date: str = Form(...),
    shutdown_time: str = Form(...),
    kiosk_id: str = Form(""),
):
    """Add a date-specific shutdown override."""
    clean_date = override_date.strip()
    clean_time = shutdown_time.strip()
    if not _DATE_RE.match(clean_date) or not _TIME_RE.match(clean_time):
        if _is_htmx(request):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid date (YYYY-MM-DD) or time (HH:MM).",
            )
        return RedirectResponse(
            url=f"/?error={quote_plus('Invalid override date or shutdown time.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    client = request.app.state.db
    await add_schedule_override(client, clean_date, clean_time, kiosk_id)

    if _is_htmx(request):
        overrides = await list_schedule_overrides(client)
        response = templates.TemplateResponse(
            request,
            "partials/overrides_list.html",
            {"overrides": overrides, "today_date": get_today_date_str()},
        )
        response.headers["HX-Trigger"] = "overridesChanged"
        return response

    return RedirectResponse(
        url=f"/?message={quote_plus(f'Added schedule override for {clean_date}.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/overrides/{override_id}/delete", dependencies=[Depends(verify_admin_auth)])
async def delete_override_route(override_id: int, request: Request):
    """Delete a schedule override by ID."""
    client = request.app.state.db
    await delete_schedule_override(client, override_id)

    if _is_htmx(request):
        overrides = await list_schedule_overrides(client)
        response = templates.TemplateResponse(
            request,
            "partials/overrides_list.html",
            {"overrides": overrides, "today_date": get_today_date_str()},
        )
        response.headers["HX-Trigger"] = "overridesChanged"
        return response

    return RedirectResponse(
        url=f"/?message={quote_plus('Deleted schedule override.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
