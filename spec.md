# Kiosk Manager — Project Specification (v0.1.0 MVP)

## 1. Overview
A lightweight, open-source fleet manager for 15–20 Windows PCs running as public interactive kiosks (displaying ThingLink or similar web pages). Because kiosks sit on public Wi-Fi behind NAT, the system uses a **pull-based heartbeat model**: kiosks initiate all connections outbound to a central web server.

## 2. Tech Stack & Strict Guardrails
* **Language:** Python 3.11+ for both the server and the Windows agent.
* **Server & Hosting:** FastAPI + Uvicorn deployed on **Render (Free Tier)**, Jinja2 templates + HTMX (via CDN).
* **Database:** **Turso (hosted libSQL)** using standard SQLite SQL syntax via the official Python `libsql-client` (or `libsql`) package.
* **Windows Agent:** Python + Playwright (controlling Edge or Chrome in kiosk mode), run at startup via Windows Task Scheduler.
* **Rules for AI Assistants:**
  * Keep dependencies minimal. Prefer Python's standard library where possible.
  * **No** JavaScript build steps (no React, Vue, Vite, or npm).
  * **No** heavy ORMs or migration frameworks for v0.1 (use a simple `init_db()` SQL script run on startup).
  * All secrets (`TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `AGENT_API_KEY`, `ADMIN_PASSWORD`) must be loaded from environment variables (`.env` locally, Render Environment tab in production), never hardcoded.

## 3. Data Model (Turso / libSQL)
1. **`kiosks`**
   * `id` (TEXT, PRIMARY KEY — unique slug, e.g., `lobby-east`)
   * `name` (TEXT — display name)
   * `target_url` (TEXT — URL the kiosk should display)
   * `custom_js` (TEXT, nullable — JS injected on page load, replacing Greasemonkey)
   * `js_hash` (TEXT, nullable — short SHA-256 hex digest of `custom_js`, recalculated whenever `custom_js` is saved)
   * `default_shutdown_time` (TEXT — 24h `HH:MM`, e.g., `21:00`)
   * `pending_command` (TEXT, nullable — `reboot`, `shutdown`, `reload`, or `null`)
   * `last_seen` (TEXT — ISO-8601 UTC timestamp of last heartbeat)
   * `last_status` (TEXT — e.g., `ok`, `browser_error`, `url_mismatch`)
   * `current_url` (TEXT — URL the kiosk reports it is actually showing)

2. **`schedule_overrides`**
   * `id` (INTEGER, PRIMARY KEY AUTOINCREMENT)
   * `override_date` (TEXT — `YYYY-MM-DD`)
   * `shutdown_time` (TEXT — 24h `HH:MM`)
   * `kiosk_id` (TEXT, nullable — `null` applies to all kiosks; specific ID overrides one kiosk)

## 4. API Contract

### Authentication
* **Agent endpoints:** Require `X-API-Key` header matching `AGENT_API_KEY`.
* **Web Dashboard:** Protected by HTTP Basic Auth (or simple signed session cookie) using `ADMIN_PASSWORD`.

### Health Check
`GET /health` -> Returns `{"status": "ok"}` (HTTP 200) for Render health checks.

### Heartbeat Endpoint
`POST /api/heartbeat` (called by each kiosk every 60 seconds)

**Request JSON (Agent -> Server):**
```json
{
  "kiosk_id": "lobby-east",
  "status": "ok",
  "current_url": "[https://www.thinglink.com/scene/12345](https://www.thinglink.com/scene/12345)",
  "current_js_hash": "a1b2c3d4e5f6"
}
```

**Response JSON (Server -> Agent):**
```json
{
  "target_url": "[https://www.thinglink.com/scene/12345](https://www.thinglink.com/scene/12345)",
  "js_hash": "a1b2c3d4e5f6",
  "shutdown_time_today": "21:00",
  "command": null
}
```
*Rules:*
* Do **not** include `custom_js` in the heartbeat response to keep bandwidth minimal.
* When returning a non-null `command`, immediately clear `pending_command` in Turso so the kiosk does not enter a reboot loop.

### Script Download Endpoint
`GET /api/kiosks/{kiosk_id}/script` (called by the agent **only** when the heartbeat `js_hash` does not match its locally cached `js_hash`)

**Response JSON (Server -> Agent):**
```json
{
  "js_hash": "9f8e7d6c5b4a",
  "custom_js": "document.querySelector('.banner')?.remove();"
}
```

## 5. Windows Agent Behavior & Fail-Safes
* **Startup Jitter & Cold-Start Tolerance:** Wait a random `5–30` seconds on startup before the first heartbeat so kiosks do not hit Render simultaneously when building power returns. Catch HTTP timeouts and `502/503` errors gracefully (Render free tier takes ~60s to wake from overnight sleep) and retry on the next 60-second cycle without crashing.
* **Local Config & Script Cache (`local_state.json`):** Persist `target_url`, `js_hash`, `custom_js`, and `shutdown_time_today` locally. If `js_hash` in a heartbeat differs from the cached value (or is newly non-null), fetch `GET /api/kiosks/{kiosk_id}/script`, update `local_state.json`, and reload the page. If `js_hash` is `null`, clear the cached script.
* **Browser Control:** Launch Chromium/Edge in fullscreen kiosk mode via Playwright using the cached `target_url` on boot (even if offline). Inject cached `custom_js` on every page load. If `target_url` changes, navigate without restarting the OS.
* **Self-Healing:** If the browser crashes or closes unexpectedly, relaunch it automatically and report `browser_error` on the next heartbeat.
* **Offline Shutdown Fail-Safe (Critical):** Building power is cut nightly. A local background loop checks the system clock every 30 seconds against the cached `shutdown_time_today` in `local_state.json`. If the current time matches or passes `shutdown_time_today` (even if Wi-Fi or Render is unreachable), execute `shutdown /s /t 30 /f`.
* **Commands:**
  * `reboot` -> `shutdown /r /t 5 /f`
  * `shutdown` -> `shutdown /s /t 5 /f`
  * `reload` -> reload the current Playwright page and re-inject cached `custom_js`

## 6. Web Dashboard (MVP Features)
* **Kiosk Overview Table:** Lists all kiosks with a live status badge (**Online** if `last_seen` is under 3 minutes ago, otherwise **Offline**), current URL, today's shutdown time, and quick action buttons (`Reboot`, `Shutdown`, `Reload`, `Edit`).
* **Kiosk Edit View:** Update `name`, `target_url`, `default_shutdown_time`, and `custom_js` (plain textarea). Saving `custom_js` automatically computes and stores its new `js_hash` (first 12 chars of SHA-256, or `null` if empty).
* **Schedule Overrides:** Simple form to add/delete date-specific shutdown times (e.g., "Keep all kiosks on until 22:30 on 2026-12-15").

## 7. Out of Scope for v0.1.0
Do **not** implement the following yet:
* Live screenshot previews or VNC/remote desktop
* Role-based user accounts or OAuth/Microsoft Entra login
* Calendar (`.ics`) or OneDrive file syncing
* Packaged `.exe` auto-updater (v0.1 relies on optional `git pull` on boot)
