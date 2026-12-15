# Kiosk Manager

A lightweight, open-source fleet manager for Windows PCs running as public web kiosks. Designed for kiosks connected to public Wi-Fi behind NAT, it uses a **pull-based heartbeat architecture** so kiosks initiate all connections outbound to a central web dashboard.

## Features
* **Fleet Status Monitoring:** Track online/offline status, last check-in time, and active URL across all kiosks.
* **Remote URL & Script Management:** Change any kiosk's target webpage on demand and inject custom JavaScript on page load (replacing Greasemonkey/Tampermonkey) using hash-based caching so scripts are only downloaded when updated.
* **Centralized Shutdown Schedules:** Set a default daily shutdown time per kiosk plus date-specific overrides for special events.
* **Offline Shutdown Fail-Safe:** Each kiosk syncs its daily shutdown time to a `SYSTEM`-level Windows Task Scheduler job (`Kiosk Manager Shutdown`) and caches it in `local_state.json`, so it shuts down cleanly on schedule even if Wi-Fi, the central server, or the agent is unreachable before building power is cut.
* **Touch Gesture Lockdown & Inactivity Auto-Reload:** Per-kiosk controls to disable Windows/Edge escape gestures and pinch-to-zoom (with customizable zoom auto-reset), plus automatic reload after configurable inactivity.
* **Controlled Windows Updates:** Sets Windows Update to download-only mode (no mid-day auto-reboots or surprise updates before nightly power cuts) with on-demand **Install Windows Updates** controls per kiosk or fleet-wide.
* **Remote Power Controls:** Trigger an on-demand `Reload`, `Reboot`, `Shutdown`, or `Update` from the web dashboard.

## Architecture
* **Central Server (`server/`):** Python + FastAPI + Jinja2/HTMX backed by **Turso** (hosted libSQL) and hosted on **Render**.
* **Windows Agent (`agent/`):** Python + Playwright (controlling Edge or Chrome in kiosk mode), launched at boot via Windows Task Scheduler.

## Quick Start: Central Server

1. **Create a Turso Database**
   * Create a free database at [turso.tech](https://turso.tech) and copy your `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`.
2. **Configure Environment Variables**
   * Copy `.env.example` to `.env` and set `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `AGENT_API_KEY`, and `ADMIN_PASSWORD`.
   * *(Optional — Multiple Dashboard Users)* Set `DASHBOARD_USERS` (in `.env` locally or Render's **Environment** tab in production) to comma-separated `username:password` pairs (e.g., `DASHBOARD_USERS=alice:pass1,bob:pass2`). Usernames are matched case-insensitively, passwords may contain `:`, and `ADMIN_PASSWORD` continues to work for the `admin` username. To add or revoke a user, update `DASHBOARD_USERS` and redeploy/save.
3. **Run Locally**
   ```bash
   cd server
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   uvicorn main:app --reload
   ```

## Quick Start: Windows Kiosk Agent

### Automated Installer (Recommended)

Open **PowerShell as Administrator** on the Windows 10/11 kiosk (logged into the kiosk user account) and run:

```powershell
irm https://raw.githubusercontent.com/DenRosl/kiosk-manager/main/agent/install_kiosk.ps1 | iex
```

To pre-fill `-ServerUrl` and `-ApiKey` in the remote one-liner (so each kiosk only prompts for `KIOSK_ID`), wrap `irm` in `[scriptblock]::Create(...)` so PowerShell passes the flags to the installer instead of `irm`:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/DenRosl/kiosk-manager/main/agent/install_kiosk.ps1))) -ServerUrl "https://kiosk-manager-xxxx.onrender.com" -ApiKey "YOUR_KEY"
```

The installer will automatically:
1. Install **Git** and **Python 3.11+** via `winget` if missing.
2. Clone (or update) this repo into `C:\kiosk-manager`.
3. Create `agent\.venv` and install Python dependencies.
4. Prompt for `SERVER_URL`, `KIOSK_ID` (defaults to the PC's hostname), and `AGENT_API_KEY`, and write `agent\.env`.
5. Register the **Kiosk Manager Agent** Windows Task Scheduler job (at logon, highest privileges, no 3-day limit), set display/sleep/hibernate timeouts to **Never**, check whether **Windows Auto-Logon** is enabled (offering to configure it if not), and optionally launch the agent immediately.

**Useful options** (when running `C:\kiosk-manager\agent\install_kiosk.ps1` locally or from a USB drive):
```powershell
# Pre-fill server URL and API key so each kiosk only asks for KIOSK_ID
.\install_kiosk.ps1 -ServerUrl "https://kiosk-manager-xxxx.onrender.com" -ApiKey "YOUR_KEY"

# Install in safe dry-run test mode (logs shutdown/reboot instead of executing)
.\install_kiosk.ps1 -DryRun

# Remove scheduled tasks, restore gesture defaults, and optionally delete C:\kiosk-manager
.\install_kiosk.ps1 -Uninstall
```

### Manual Setup

1. **Clone the Repository on the Windows Kiosk**
   ```powershell
   git clone https://github.com/DenRosl/kiosk-manager.git C:\kiosk-manager
   cd C:\kiosk-manager\agent
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
   *(Microsoft Edge is used by default on Windows. If you prefer Playwright's bundled Chromium instead, run `playwright install chromium` and set `BROWSER_CHANNEL=` in `.env`.)*

2. **Configure `.env`**
   * Copy `.env.example` to `.env` in `C:\kiosk-manager\` (or `C:\kiosk-manager\agent\`) and set:
     * `SERVER_URL` — your Render URL (e.g., `https://kiosk-manager-xxxx.onrender.com`)
     * `KIOSK_ID` — unique slug for this PC (e.g., `lobby-east`)
     * `AGENT_API_KEY` — must match the `AGENT_API_KEY` in Render's Environment tab

3. **Auto-Start via Windows Task Scheduler**
   * Open **Task Scheduler** → **Create Task…**
   * **General:** Name it `Kiosk Manager Agent`, select **Run only when user is logged on** (required so the browser opens on the interactive desktop), and check **Run with highest privileges**.
   * **Triggers:** New → **At log on** (for the kiosk user account).
   * **Actions:** New → **Start a program** → Program/script: `C:\kiosk-manager\agent\start_kiosk.bat`
   * **Settings:** Uncheck **Stop the task if it runs longer than 3 days**.
   * On every boot, `start_kiosk.bat` waits briefly for Wi-Fi, runs `git pull --ff-only` (skipping gracefully if offline), and launches `agent\kiosk_agent.py`.

## Uninstalling the Windows Kiosk Agent

### Automated Uninstall (Recommended)
Open **PowerShell as Administrator** and run:
```powershell
C:\kiosk-manager\agent\install_kiosk.ps1 -Uninstall
```
This removes both scheduled tasks (`Kiosk Manager Agent` and `Kiosk Manager Shutdown`), restores Windows touch/Edge gesture registry defaults, and prompts whether to delete `C:\kiosk-manager`.

### Manual Uninstall
If the installer script is unavailable or you prefer to clean up manually, open **PowerShell as Administrator** (e.g. via Chrome Remote Desktop or `Ctrl+Alt+Del` → Task Manager → File → Run new task → `powershell` with administrative privileges):

1. **Stop the Running Agent and Kiosk Browser**
   * Open **Task Manager** and end the `python.exe` process running `kiosk_agent.py` (stopping it first prevents the supervisor loop from relaunching Edge/Chrome), then close the kiosk browser window (or press `Alt+F4`).
   * Or via PowerShell:
     ```powershell
     Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
       Where-Object { $_.CommandLine -like "*kiosk_agent.py*" } |
       ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
     # If the taskbar stays hidden after force-killing the agent, restart Explorer:
     Stop-Process -Name explorer -Force; Start-Process explorer.exe
     ```

2. **Remove the Windows Task Scheduler Jobs**
   * Open **Task Scheduler** → **Task Scheduler Library**, right-click and delete both **`Kiosk Manager Agent`** and **`Kiosk Manager Shutdown`** (if present).
   * Or via PowerShell:
     ```powershell
     Unregister-ScheduledTask -TaskName "Kiosk Manager Agent" -Confirm:$false -ErrorAction SilentlyContinue
     Unregister-ScheduledTask -TaskName "Kiosk Manager Shutdown" -Confirm:$false -ErrorAction SilentlyContinue
     ```

3. **Restore Windows Touch, Edge Gesture & Post-Update OOBE Defaults**
   * Reset the registry values modified by `kiosk_agent.py` back to Windows defaults:
     ```powershell
     Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\EdgeUI" -Name "AllowEdgeSwipe" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name "TouchGestureSetting" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Edge" -Name "KioskSwipeGesturesEnabled" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\UserProfileEngagement" -Name "ScoobeSystemSettingEnabled" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager" -Name "SubscribedContent-310093Enabled" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager" -Name "SubscribedContent-338389Enabled" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\PushNotifications" -Name "ToastEnabled" -Value 1 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent" -Name "DisableSoftLanding" -Value 0 -Type DWord -ErrorAction SilentlyContinue
     Set-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent" -Name "DisableWindowsConsumerFeatures" -Value 0 -Type DWord -ErrorAction SilentlyContinue
     Remove-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" -Name "NoAutoUpdate","AUOptions","NoAutoRebootWithLoggedOnUsers" -ErrorAction SilentlyContinue
     Remove-ItemProperty -Path "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate" -Name "DeferFeatureUpdates","DeferFeatureUpdatesPeriodInDays" -ErrorAction SilentlyContinue
     ```
   * Sign out and back in (or reboot) so Windows Shell and Windows 11 touch gestures pick up the restored defaults.

4. **Delete the Local Files**
   ```powershell
   Remove-Item -Path "C:\kiosk-manager" -Recurse -Force
   ```
   *(Optional: remove the kiosk entry from the central web dashboard under **Edit Kiosk → Delete Kiosk**.)*


