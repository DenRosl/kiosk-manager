# Kiosk Manager

A lightweight, open-source fleet manager for Windows PCs running as public web kiosks. Designed for kiosks connected to public Wi-Fi behind NAT, it uses a **pull-based heartbeat architecture** so kiosks initiate all connections outbound to a central web dashboard.

## Features
* **Fleet Status Monitoring:** Track online/offline status, last check-in time, and active URL across all kiosks.
* **Remote URL & Script Management:** Change any kiosk's target webpage on demand and inject custom JavaScript on page load (replacing Greasemonkey/Tampermonkey) using hash-based caching so scripts are only downloaded when updated.
* **Centralized Shutdown Schedules:** Set a default daily shutdown time per kiosk plus date-specific overrides for special events.
* **Offline Shutdown Fail-Safe:** Each kiosk caches its daily shutdown time locally (`local_state.json`) and shuts down cleanly on schedule even if Wi-Fi or the central server is unreachable before building power is cut.
* **Remote Power Controls:** Trigger an on-demand `Reload`, `Reboot`, or `Shutdown` from the web dashboard.

## Architecture
* **Central Server (`server/`):** Python + FastAPI + Jinja2/HTMX backed by **Turso** (hosted libSQL) and hosted on **Render**.
* **Windows Agent (`agent/`):** Python + Playwright (controlling Edge or Chrome in kiosk mode), launched at boot via Windows Task Scheduler.

## Quick Start: Central Server

1. **Create a Turso Database**
   * Create a free database at [turso.tech](https://turso.tech) and copy your `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`.
2. **Configure Environment Variables**
   * Copy `.env.example` to `.env` and set `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `AGENT_API_KEY`, and `ADMIN_PASSWORD`.
3. **Run Locally**
   ```bash
   cd server
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   uvicorn main:app --reload
