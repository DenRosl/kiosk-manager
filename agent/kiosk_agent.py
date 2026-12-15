"""
Windows Kiosk Agent for Kiosk Manager (v0.1.0 MVP).

Features:
- Pull-based 60s heartbeat to central server (with 5-30s startup jitter & Render cold-start tolerance)
- Local config & custom_js cache in local_state.json (atomic writes)
- Fullscreen Chromium/Edge kiosk mode via Playwright with custom_js injection on every page load
- Self-healing browser relaunch on crash/close (reports 'browser_error')
- Windows Task Scheduler daily shutdown job (SYSTEM-level 'shutdown.exe /s /t 30 /f', synced on boot & heartbeat changes)
- Remote commands: reload, reboot, shutdown
"""

from __future__ import annotations

import atexit
import base64
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import random
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# Configuration & Logging
# ---------------------------------------------------------------------------

AGENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENT_DIR.parent

# Load .env from repo root and agent/ (agent/.env overrides root .env if both exist).
load_dotenv(REPO_ROOT / ".env")
load_dotenv(AGENT_DIR / ".env", override=True)

SERVER_URL = os.getenv("SERVER_URL", "").strip().rstrip("/")
KIOSK_ID = os.getenv("KIOSK_ID", "").strip()
AGENT_API_KEY = os.getenv("AGENT_API_KEY", "").strip()

# Optional tuning via environment variables
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "msedge").strip()  # 'msedge', 'chrome', or '' for bundled chromium
HEARTBEAT_INTERVAL_SEC = int(os.getenv("HEARTBEAT_INTERVAL_SEC", "60"))
SHUTDOWN_TASK_NAME = os.getenv("SHUTDOWN_TASK_NAME", "Kiosk Manager Shutdown").strip() or "Kiosk Manager Shutdown"
HTTP_TIMEOUT_SEC = int(os.getenv("HTTP_TIMEOUT_SEC", "20"))
DRY_RUN_POWER = os.getenv("DRY_RUN_POWER", "").strip().lower() in {"1", "true", "yes"}
_NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

STATE_FILE = AGENT_DIR / "local_state.json"
LOG_FILE = AGENT_DIR / "kiosk_agent.log"
BROWSER_PROFILE_DIR = AGENT_DIR / "browser_profile"

DEFAULT_STATE: dict[str, Any] = {
    "target_url": "",
    "js_hash": None,
    "custom_js": None,
    "shutdown_time_today": "21:00",
    "disable_escape_gestures": True,
    "disable_pinch_zoom": True,
    "zoom_reset_seconds": 30,
    "inactivity_reload_minutes": 10,
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"),
    ],
)
logger = logging.getLogger("kiosk-agent")


# ---------------------------------------------------------------------------
# Local State Persistence (Atomic JSON Cache)
# ---------------------------------------------------------------------------


class LocalStateStore:
    """Thread-safe local_state.json store using atomic file replacement."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._state: dict[str, Any] = dict(DEFAULT_STATE)
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in DEFAULT_STATE:
                    if key in data:
                        self._state[key] = data[key]
            logger.info("Loaded cached state from %s", self._path)
        except Exception as exc:
            logger.warning("Failed to read %s (%s); using defaults.", self._path, exc)

    def _save_locked(self) -> None:
        tmp_path = self._path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def update(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            changed = False
            for key, value in kwargs.items():
                if key in DEFAULT_STATE and self._state.get(key) != value:
                    self._state[key] = value
                    changed = True
            if changed or not self._path.exists():
                self._save_locked()
            return dict(self._state)


# ---------------------------------------------------------------------------
# Windows Power Helpers
# ---------------------------------------------------------------------------


def execute_power_command(args: list[str], reason: str) -> None:
    """Run a Windows shutdown/reboot command (or log it in DRY_RUN_POWER mode)."""
    cmd_str = " ".join(args)
    if DRY_RUN_POWER or os.name != "nt":
        logger.warning("[DRY RUN / NON-WINDOWS] Would execute '%s' (%s)", cmd_str, reason)
        return

    logger.warning("Executing '%s' (%s)", cmd_str, reason)
    try:
        subprocess.run(args, check=False)
    except Exception as exc:
        logger.error("Failed to execute '%s': %s", cmd_str, exc)


def set_windows_taskbar_visible(visible: bool) -> None:
    """Show or hide the Windows taskbar (primary + secondary monitors) without killing explorer.exe."""
    if DRY_RUN_POWER or os.name != "nt":
        return

    import ctypes

    user32 = ctypes.windll.user32
    sw_cmd = 5 if visible else 0  # SW_SHOW = 5, SW_HIDE = 0

    try:
        hwnd = user32.FindWindowW("Shell_TrayWnd", None)
        if hwnd:
            is_vis = bool(user32.IsWindowVisible(hwnd))
            if is_vis != visible:
                user32.ShowWindow(hwnd, sw_cmd)

        # Also handle taskbars on secondary displays if present
        sec_hwnd = 0
        while True:
            sec_hwnd = user32.FindWindowExW(0, sec_hwnd, "Shell_SecondaryTrayWnd", None)
            if not sec_hwnd:
                break
            is_vis = bool(user32.IsWindowVisible(sec_hwnd))
            if is_vis != visible:
                user32.ShowWindow(sec_hwnd, sw_cmd)
    except Exception as exc:
        logger.debug("Failed to toggle Windows taskbar visibility (visible=%s): %s", visible, exc)


def minimize_own_console_window() -> None:
    """Minimize the cmd/Python console window on Windows so it never steals focus from the kiosk browser."""
    if DRY_RUN_POWER or os.name != "nt":
        return

    import ctypes

    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE = 6
    except Exception as exc:
        logger.debug("Failed to minimize agent console window: %s", exc)


def apply_windows_gesture_policies(disable_escape_gestures: bool) -> bool:
    """
    Apply or revert Windows OS & Edge touch-gesture registry policies.

    Returns True if any registry value changed. Restarts explorer.exe when
    Windows Shell policies change so edge-swipe rules take effect without a full reboot.
    """
    desired_dword = 0 if disable_escape_gestures else 1
    if DRY_RUN_POWER or os.name != "nt":
        logger.info(
            "[DRY RUN / NON-WINDOWS] Would set Windows gesture policies (disable_escape_gestures=%s, dword=%d)",
            disable_escape_gestures,
            desired_dword,
        )
        return False

    import winreg

    policies: list[tuple[int, str, str, bool]] = [
        # (hive, subkey, value_name, affects_explorer_shell)
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\Microsoft\Windows\EdgeUI", "AllowEdgeSwipe", True),
        (winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop", "TouchGestureSetting", True),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\Microsoft\Edge", "KioskSwipeGesturesEnabled", False),
    ]

    any_changed = False
    shell_changed = False

    for hive, subkey, value_name, affects_shell in policies:
        try:
            with winreg.CreateKeyEx(hive, subkey, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                current_val = None
                try:
                    current_val, _reg_type = winreg.QueryValueEx(key, value_name)
                except FileNotFoundError:
                    current_val = None

                if current_val != desired_dword:
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, desired_dword)
                    logger.info(
                        "Updated registry %s\\%s: %s -> %d",
                        subkey,
                        value_name,
                        current_val,
                        desired_dword,
                    )
                    any_changed = True
                    if affects_shell:
                        shell_changed = True
        except PermissionError:
            logger.warning(
                "Permission denied updating registry %s\\%s (run agent with highest privileges).",
                subkey,
                value_name,
            )
        except OSError as exc:
            logger.warning("Failed to update registry %s\\%s: %s", subkey, value_name, exc)

    if shell_changed:
        logger.info("Restarting explorer.exe so updated Windows touch gesture policies take effect...")
        try:
            subprocess.run(
                ["taskkill", "/f", "/im", "explorer.exe"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW_FLAGS,
            )
            time.sleep(0.5)
            subprocess.Popen(["explorer.exe"])
            time.sleep(1.5)
        except Exception as exc:
            logger.warning("Failed to restart explorer.exe cleanly: %s", exc)

    set_windows_taskbar_visible(not disable_escape_gestures)
    return any_changed


def apply_windows_oobe_suppression() -> bool:
    """
    Disable post-update Windows SCOOBE ("Let's finish setting up your device"),
    Welcome Experience, Microsoft 365 / OneDrive setup nags, and toast notifications.

    Returns True if any registry value was updated.
    """
    if DRY_RUN_POWER or os.name != "nt":
        logger.info("[DRY RUN / NON-WINDOWS] Would apply Windows OOBE & toast notification suppression registry keys")
        return False

    import winreg

    settings: list[tuple[int, str, str, int]] = [
        # (hive, subkey, value_name, desired_dword)
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\UserProfileEngagement",
            "ScoobeSystemSettingEnabled",
            0,
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager",
            "SubscribedContent-310093Enabled",
            0,
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager",
            "SubscribedContent-338389Enabled",
            0,
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\PushNotifications",
            "ToastEnabled",
            0,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\CloudContent",
            "DisableSoftLanding",
            1,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\CloudContent",
            "DisableWindowsConsumerFeatures",
            1,
        ),
    ]

    any_changed = False
    for hive, subkey, value_name, desired_dword in settings:
        try:
            with winreg.CreateKeyEx(hive, subkey, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                current_val = None
                try:
                    current_val, _reg_type = winreg.QueryValueEx(key, value_name)
                except FileNotFoundError:
                    current_val = None

                if current_val != desired_dword:
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, desired_dword)
                    logger.info(
                        "Updated registry %s\\%s: %s -> %d",
                        subkey,
                        value_name,
                        current_val,
                        desired_dword,
                    )
                    any_changed = True
        except PermissionError:
            logger.warning(
                "Permission denied updating registry %s\\%s (run agent with highest privileges).",
                subkey,
                value_name,
            )
        except OSError as exc:
            logger.warning("Failed to update registry %s\\%s: %s", subkey, value_name, exc)

    return any_changed


def apply_windows_power_settings() -> None:
    """Ensure Windows never turns off the display, sleeps, or hibernates."""
    if DRY_RUN_POWER or os.name != "nt":
        logger.info("[DRY RUN / NON-WINDOWS] Would set Windows powercfg display/sleep/hibernate timeouts to Never (0)")
        return

    powercfg_cmds = [
        ["powercfg", "/change", "monitor-timeout-ac", "0"],
        ["powercfg", "/change", "monitor-timeout-dc", "0"],
        ["powercfg", "/change", "standby-timeout-ac", "0"],
        ["powercfg", "/change", "standby-timeout-dc", "0"],
        ["powercfg", "/change", "hibernate-timeout-ac", "0"],
        ["powercfg", "/change", "hibernate-timeout-dc", "0"],
    ]
    failed = 0
    for cmd in powercfg_cmds:
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                creationflags=_NO_WINDOW_FLAGS,
            )
            if res.returncode != 0:
                failed += 1
        except Exception as exc:
            logger.warning("Failed to run '%s': %s", " ".join(cmd), exc)
            failed += 1
    if failed == 0:
        logger.info("Verified Windows power settings: never turn off display, sleep, or hibernate.")
    else:
        logger.warning("Applied Windows power settings with %d non-zero powercfg call(s).", failed)


def apply_windows_update_policies() -> bool:
    """
    Configure Windows Update in download-only mode (AUOptions=3) so kiosks never
    auto-install or auto-reboot mid-day or right before nightly building power cuts.

    Feature updates are deferred 180 days so on-demand maintenance installs security
    patches without triggering surprise major OS upgrades.
    """
    if DRY_RUN_POWER or os.name != "nt":
        logger.info("[DRY RUN / NON-WINDOWS] Would apply Windows Update download-only registry policies")
        return False

    import winreg

    settings: list[tuple[int, str, str, int]] = [
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU",
            "NoAutoUpdate",
            0,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU",
            "AUOptions",
            3,  # Auto download and notify for install (no auto-install / no auto-reboot)
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU",
            "NoAutoRebootWithLoggedOnUsers",
            1,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate",
            "DeferFeatureUpdates",
            1,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate",
            "DeferFeatureUpdatesPeriodInDays",
            180,
        ),
    ]

    any_changed = False
    for hive, subkey, value_name, desired_dword in settings:
        try:
            with winreg.CreateKeyEx(hive, subkey, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                current_val = None
                try:
                    current_val, _reg_type = winreg.QueryValueEx(key, value_name)
                except FileNotFoundError:
                    current_val = None

                if current_val != desired_dword:
                    winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, desired_dword)
                    logger.info(
                        "Updated registry %s\\%s: %s -> %d",
                        subkey,
                        value_name,
                        current_val,
                        desired_dword,
                    )
                    any_changed = True
        except PermissionError:
            logger.warning(
                "Permission denied updating registry %s\\%s (run agent with highest privileges).",
                subkey,
                value_name,
            )
        except OSError as exc:
            logger.warning("Failed to update registry %s\\%s: %s", subkey, value_name, exc)

    return any_changed


_WINDOWS_UPDATE_LOCK = threading.Lock()


def _run_windows_updates_worker(runtime_status: RuntimeStatus | None) -> None:
    """Search, download, and install pending Windows Updates via WUA COM API, rebooting if required."""
    try:
        if runtime_status is not None:
            runtime_status.set(status="updating")

        if DRY_RUN_POWER or os.name != "nt":
            logger.warning(
                "[DRY RUN / NON-WINDOWS] Would search, download, install Windows Updates, and reboot if required."
            )
            if runtime_status is not None:
                runtime_status.set(status="ok")
            return

        logger.info("Starting on-demand Windows Update installation...")
        ps_script = "\n".join(
            [
                "$ErrorActionPreference = 'Stop'",
                "$sysInfo = New-Object -ComObject Microsoft.Update.SystemInfo",
                "$session = New-Object -ComObject Microsoft.Update.Session",
                "$searcher = $session.CreateUpdateSearcher()",
                "$searchResult = $searcher.Search(\"IsInstalled=0 and Type='Software' and IsHidden=0\")",
                "$toDownload = New-Object -ComObject Microsoft.Update.UpdateColl",
                "$toInstall = New-Object -ComObject Microsoft.Update.UpdateColl",
                "$skippedInteractive = 0",
                "foreach ($u in $searchResult.Updates) {",
                "    if ($u.InstallationBehavior.CanRequestUserInput) { $skippedInteractive++; continue }",
                "    if (-not $u.EulaAccepted) { $u.AcceptEula() }",
                "    if (-not $u.IsDownloaded) { [void]$toDownload.Add($u) }",
                "    [void]$toInstall.Add($u)",
                "}",
                "if ($toDownload.Count -gt 0) {",
                "    $downloader = $session.CreateUpdateDownloader()",
                "    $downloader.Updates = $toDownload",
                "    [void]$downloader.Download()",
                "}",
                "$ready = New-Object -ComObject Microsoft.Update.UpdateColl",
                "foreach ($u in $toInstall) {",
                "    if ($u.IsDownloaded) { [void]$ready.Add($u) }",
                "}",
                "$installedCount = 0",
                "$rebootRequired = [bool]$sysInfo.RebootRequired "
                "-or (Test-Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\WindowsUpdate\\Auto Update\\RebootRequired') "
                "-or (Test-Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Component Based Servicing\\RebootPending')",
                "$resultCode = 0",
                "if ($ready.Count -gt 0) {",
                "    $installer = $session.CreateUpdateInstaller()",
                "    $installer.Updates = $ready",
                "    $installer.AllowSourcePrompts = $false",
                "    $res = $installer.Install()",
                "    $resultCode = [int]$res.ResultCode",
                "    $rebootRequired = $rebootRequired -or [bool]$res.RebootRequired",
                "    for ($i = 0; $i -lt $ready.Count; $i++) {",
                "        if ($res.GetUpdateResult($i).ResultCode -eq 2) { $installedCount++ }",
                "    }",
                "}",
                "Write-Output ('FOUND=' + $searchResult.Updates.Count)",
                "Write-Output ('SKIPPED_INTERACTIVE=' + $skippedInteractive)",
                "Write-Output ('READY=' + $ready.Count)",
                "Write-Output ('INSTALLED=' + $installedCount)",
                "Write-Output ('RESULT_CODE=' + $resultCode)",
                "Write-Output ('REBOOT_REQUIRED=' + $rebootRequired.ToString().ToLower())",
            ]
        )
        encoded_cmd = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")

        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded_cmd,
            ],
            capture_output=True,
            text=True,
            timeout=3600,
            check=False,
            creationflags=_NO_WINDOW_FLAGS,
        )

        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout or "").strip()
            logger.error("Windows Update failed (exit %d): %s", proc.returncode, err_detail)
            if runtime_status is not None:
                runtime_status.set(status="update_error")
            return

        kv: dict[str, str] = {}
        for line in (proc.stdout or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()

        found = kv.get("FOUND", "0")
        skipped_interactive = kv.get("SKIPPED_INTERACTIVE", "0")
        ready = kv.get("READY", "0")
        installed = kv.get("INSTALLED", "0")
        result_code = kv.get("RESULT_CODE", "0")
        reboot_required = kv.get("REBOOT_REQUIRED", "false").lower() == "true"

        logger.info(
            "Windows Update finished: found=%s skipped_interactive=%s ready=%s installed=%s result_code=%s reboot_required=%s",
            found,
            skipped_interactive,
            ready,
            installed,
            result_code,
            reboot_required,
        )

        if reboot_required:
            execute_power_command(
                ["shutdown", "/r", "/t", "10", "/f"],
                reason="Windows Updates installed (reboot required)",
            )
        elif runtime_status is not None:
            runtime_status.set(status="ok")
    except Exception as exc:
        logger.error("Unexpected error during Windows Update run: %s", exc)
        if runtime_status is not None:
            runtime_status.set(status="update_error")
    finally:
        _WINDOWS_UPDATE_LOCK.release()


def trigger_windows_updates_async(runtime_status: RuntimeStatus | None = None) -> bool:
    """Start an on-demand Windows Update run in a background thread if one is not already active."""
    if not _WINDOWS_UPDATE_LOCK.acquire(blocking=False):
        logger.info("Windows Update run already in progress; ignoring duplicate update command.")
        return False

    worker = threading.Thread(
        target=_run_windows_updates_worker,
        args=(runtime_status,),
        name="windows-update-worker",
        daemon=True,
    )
    worker.start()
    return True


def get_windows_last_input_info() -> tuple[int, float] | None:
    """
    Return (last_input_tick_ms, idle_seconds) using Win32 GetLastInputInfo.

    Tracks touch, mouse, and keyboard input across the interactive desktop
    (including inside cross-origin iframes). Returns None on non-Windows.
    """
    if os.name != "nt":
        return None

    import ctypes

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint),
            ("dwTime", ctypes.c_uint32),
        ]

    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        now_tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (now_tick - (lii.dwTime & 0xFFFFFFFF)) & 0xFFFFFFFF
        return int(lii.dwTime & 0xFFFFFFFF), elapsed_ms / 1000.0
    except Exception as exc:
        logger.debug("GetLastInputInfo failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Windows Task Scheduler Daily Shutdown Sync
# ---------------------------------------------------------------------------


def parse_hhmm(value: str | None) -> tuple[int, int] | None:
    if not value or ":" not in value:
        return None
    parts = value.strip().split(":", 1)
    try:
        hour, minute = int(parts[0]), int(parts[1])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except ValueError:
        pass
    return None


def sync_windows_shutdown_task(shutdown_time: str | None) -> bool:
    """
    Create or update the Windows Task Scheduler daily shutdown task.

    Runs as NT AUTHORITY\\SYSTEM with StartWhenAvailable disabled so:
    - Scheduled shutdowns still fire even if kiosk_agent.py is closed or no user is logged on.
    - Booting a kiosk after closing time for maintenance will not immediately trigger a missed shutdown.
    """
    parsed = parse_hhmm(shutdown_time)
    if not parsed:
        logger.warning("Invalid shutdown_time '%s'; skipping Task Scheduler sync.", shutdown_time)
        return False

    hour, minute = parsed
    hhmm = f"{hour:02d}:{minute:02d}"

    if DRY_RUN_POWER or os.name != "nt":
        logger.info(
            "[DRY RUN / NON-WINDOWS] Would sync Windows Scheduled Task '%s' to %s daily (shutdown.exe /s /t 30 /f)",
            SHUTDOWN_TASK_NAME,
            hhmm,
        )
        return False

    escaped_task_name = SHUTDOWN_TASK_NAME.replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$taskName = '{escaped_task_name}'; "
        "$action = New-ScheduledTaskAction -Execute 'shutdown.exe' -Argument '/s /t 30 /f'; "
        f"$trigger = New-ScheduledTaskTrigger -Daily -At '{hhmm}'; "
        "$principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\\SYSTEM' -LogonType ServiceAccount -RunLevel Highest; "
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew; "
        "Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal "
        "-Settings $settings -Description 'Daily kiosk shutdown managed by Kiosk Manager.' -Force | Out-Null"
    )

    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                ps_script,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=_NO_WINDOW_FLAGS,
        )
        if result.returncode == 0:
            logger.info("Synced Windows Scheduled Task '%s' to %s daily.", SHUTDOWN_TASK_NAME, hhmm)
            return True
        err_msg = (result.stderr or result.stdout or "").strip()
        logger.error(
            "Failed to sync Windows Scheduled Task '%s' (exit %d): %s",
            SHUTDOWN_TASK_NAME,
            result.returncode,
            err_msg,
        )
        return False
    except Exception as exc:
        logger.error("Error syncing Windows Scheduled Task '%s': %s", SHUTDOWN_TASK_NAME, exc)
        return False


# ---------------------------------------------------------------------------
# Heartbeat & Script Sync Thread (60s Loop + Cold-Start Tolerance)
# ---------------------------------------------------------------------------


class RuntimeStatus:
    """Thread-safe holder for live browser status reported in heartbeats."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status = "ok"
        self._current_url = ""

    def set(self, status: str | None = None, current_url: str | None = None) -> None:
        with self._lock:
            if status is not None:
                self._status = status
            if current_url is not None:
                self._current_url = current_url

    def get_and_clear_transient_error(self) -> tuple[str, str]:
        with self._lock:
            st = self._status
            url = self._current_url
            if st == "browser_error":
                # Report browser_error once on the next heartbeat, then return to ok.
                self._status = "ok"
            return st, url


def _fetch_script(session: requests.Session, headers: dict[str, str]) -> dict[str, Any] | None:
    url = f"{SERVER_URL}/api/kiosks/{KIOSK_ID}/script"
    try:
        resp = session.get(url, headers=headers, timeout=HTTP_TIMEOUT_SEC)
        if resp.status_code in (502, 503, 504):
            logger.warning("Server waking up (%s) while fetching script; will retry next cycle.", resp.status_code)
            return None
        resp.raise_for_status()
        return resp.json()
    except (requests.Timeout, requests.ConnectionError) as exc:
        logger.warning("Network error fetching script (%s); will retry next cycle.", exc)
        return None
    except requests.RequestException as exc:
        logger.error("HTTP error fetching script: %s", exc)
        return None


def heartbeat_loop(
    state_store: LocalStateStore,
    runtime_status: RuntimeStatus,
    browser_actions: queue.Queue[str],
    stop_event: threading.Event,
) -> None:
    """Wait random startup jitter (5-30s), then send heartbeats every 60s."""
    if not SERVER_URL or not KIOSK_ID or not AGENT_API_KEY:
        logger.error(
            "SERVER_URL, KIOSK_ID, and AGENT_API_KEY must be set in .env. "
            "Heartbeat loop disabled; running offline with cached local_state.json."
        )
        return

    jitter = random.uniform(5.0, 30.0)
    logger.info("Waiting %.1fs startup jitter before first heartbeat...", jitter)
    if stop_event.wait(jitter):
        return

    session = requests.Session()
    headers = {"X-API-Key": AGENT_API_KEY}
    heartbeat_url = f"{SERVER_URL}/api/heartbeat"

    while not stop_event.is_set():
        cached = state_store.snapshot()
        status_str, current_url = runtime_status.get_and_clear_transient_error()

        payload = {
            "kiosk_id": KIOSK_ID,
            "status": status_str,
            "current_url": current_url,
            "current_js_hash": cached.get("js_hash"),
        }

        try:
            resp = session.post(heartbeat_url, json=payload, headers=headers, timeout=HTTP_TIMEOUT_SEC)
            if resp.status_code in (502, 503, 504):
                logger.warning(
                    "Server returned %s (likely Render cold start); retrying in %ds.",
                    resp.status_code,
                    HEARTBEAT_INTERVAL_SEC,
                )
            elif resp.status_code == 401:
                logger.error("Heartbeat rejected (401 Unauthorized). Check AGENT_API_KEY.")
            else:
                resp.raise_for_status()
                data = resp.json()
                _handle_heartbeat_response(
                    data,
                    state_store,
                    session,
                    headers,
                    browser_actions,
                    runtime_status=runtime_status,
                )
        except (requests.Timeout, requests.ConnectionError) as exc:
            logger.warning("Heartbeat network/timeout error (%s); retrying in %ds.", exc, HEARTBEAT_INTERVAL_SEC)
        except Exception as exc:
            logger.error("Unexpected heartbeat error: %s", exc)

        stop_event.wait(HEARTBEAT_INTERVAL_SEC)


def _handle_heartbeat_response(
    data: dict[str, Any],
    state_store: LocalStateStore,
    session: requests.Session,
    headers: dict[str, str],
    browser_actions: queue.Queue[str],
    runtime_status: RuntimeStatus | None = None,
) -> None:
    cached = state_store.snapshot()
    need_navigate = False
    need_reload = False
    need_relaunch = False
    escape_policy_changed = False
    shutdown_time_changed = False

    new_target_url = (data.get("target_url") or "").strip()
    new_shutdown_time = (data.get("shutdown_time_today") or "").strip() or cached["shutdown_time_today"]
    server_js_hash = data.get("js_hash")
    command = data.get("command")

    cached_disable_escape = bool(cached.get("disable_escape_gestures", True))
    cached_disable_pinch = bool(cached.get("disable_pinch_zoom", True))
    cached_zoom_reset_sec = max(0, int(cached.get("zoom_reset_seconds", 30) or 0))
    cached_inactivity_min = max(0, int(cached.get("inactivity_reload_minutes", 10) or 0))
    new_disable_escape = (
        bool(data["disable_escape_gestures"]) if "disable_escape_gestures" in data else cached_disable_escape
    )
    new_disable_pinch = (
        bool(data["disable_pinch_zoom"]) if "disable_pinch_zoom" in data else cached_disable_pinch
    )
    if "zoom_reset_seconds" in data and data["zoom_reset_seconds"] is not None:
        try:
            new_zoom_reset_sec = max(0, int(data["zoom_reset_seconds"]))
        except (TypeError, ValueError):
            new_zoom_reset_sec = cached_zoom_reset_sec
    else:
        new_zoom_reset_sec = cached_zoom_reset_sec
    if "inactivity_reload_minutes" in data and data["inactivity_reload_minutes"] is not None:
        try:
            new_inactivity_min = max(0, int(data["inactivity_reload_minutes"]))
        except (TypeError, ValueError):
            new_inactivity_min = cached_inactivity_min
    else:
        new_inactivity_min = cached_inactivity_min

    updates: dict[str, Any] = {}
    if new_shutdown_time != cached.get("shutdown_time_today"):
        logger.info("Updated shutdown_time_today: %s -> %s", cached.get("shutdown_time_today"), new_shutdown_time)
        updates["shutdown_time_today"] = new_shutdown_time
        shutdown_time_changed = True

    if new_target_url != (cached.get("target_url") or ""):
        logger.info("Updated target_url: %s -> %s", cached.get("target_url"), new_target_url)
        updates["target_url"] = new_target_url
        need_navigate = True

    if new_disable_escape != cached_disable_escape:
        logger.info("Updated disable_escape_gestures: %s -> %s", cached_disable_escape, new_disable_escape)
        updates["disable_escape_gestures"] = new_disable_escape
        escape_policy_changed = True
        need_relaunch = True

    if new_disable_pinch != cached_disable_pinch:
        logger.info("Updated disable_pinch_zoom: %s -> %s", cached_disable_pinch, new_disable_pinch)
        updates["disable_pinch_zoom"] = new_disable_pinch
        need_relaunch = True

    if new_zoom_reset_sec != cached_zoom_reset_sec:
        logger.info("Updated zoom_reset_seconds: %d -> %d", cached_zoom_reset_sec, new_zoom_reset_sec)
        updates["zoom_reset_seconds"] = new_zoom_reset_sec

    if new_inactivity_min != cached_inactivity_min:
        logger.info("Updated inactivity_reload_minutes: %d -> %d", cached_inactivity_min, new_inactivity_min)
        updates["inactivity_reload_minutes"] = new_inactivity_min

    # Script hash sync: only download custom_js when hash changes.
    cached_hash = cached.get("js_hash")
    if server_js_hash is None and cached_hash is not None:
        logger.info("Clearing cached custom_js (server js_hash is null).")
        updates["js_hash"] = None
        updates["custom_js"] = None
        need_reload = True
    elif server_js_hash is not None and server_js_hash != cached_hash:
        logger.info("js_hash changed (%s -> %s); downloading custom_js...", cached_hash, server_js_hash)
        script_data = _fetch_script(session, headers)
        if script_data is not None:
            updates["js_hash"] = script_data.get("js_hash")
            updates["custom_js"] = script_data.get("custom_js")
            need_reload = True

    if updates:
        state_store.update(**updates)

    if shutdown_time_changed:
        sync_windows_shutdown_task(new_shutdown_time)

    if escape_policy_changed:
        apply_windows_gesture_policies(new_disable_escape)

    # Handle one-shot remote commands.
    if command == "reboot":
        execute_power_command(["shutdown", "/r", "/t", "5", "/f"], reason="remote reboot command")
        return
    if command == "shutdown":
        execute_power_command(["shutdown", "/s", "/t", "5", "/f"], reason="remote shutdown command")
        return
    if command == "update":
        logger.info("Received remote Windows Update command.")
        trigger_windows_updates_async(runtime_status)
    if command == "reload":
        logger.info("Received remote reload command.")
        need_reload = True

    if need_relaunch:
        browser_actions.put("relaunch")
    elif need_navigate:
        browser_actions.put("navigate")
    elif need_reload:
        browser_actions.put("reload")


# ---------------------------------------------------------------------------
# Browser Controller (Main Thread — Playwright Fullscreen Kiosk)
# ---------------------------------------------------------------------------


def _waiting_page_url() -> str:
    kiosk_label = KIOSK_ID or "unconfigured"
    html = (
        "<!DOCTYPE html><html><body style='margin:0;height:100vh;display:flex;"
        "align-items:center;justify-content:center;background:#111827;color:#f9fafb;"
        "font-family:Segoe UI,sans-serif;text-align:center;'>"
        f"<div><h1>Kiosk Ready</h1><p>ID: <code>{kiosk_label}</code></p>"
        "<p style='color:#9ca3af;'>Waiting for a Target URL from Kiosk Manager...</p>"
        "</div></body></html>"
    )
    from urllib.parse import quote

    return f"data:text/html;charset=utf-8,{quote(html)}"


def _inject_custom_js(page, state_store: LocalStateStore) -> None:
    custom_js = state_store.snapshot().get("custom_js")
    if not custom_js or not custom_js.strip():
        return
    try:
        page.evaluate(custom_js)
        logger.info("Injected custom_js (%d chars).", len(custom_js))
    except PlaywrightError as exc:
        logger.warning("Failed to inject custom_js: %s", exc)


def _build_gesture_lockdown_js(disable_escape_gestures: bool, disable_pinch_zoom: bool) -> str | None:
    """Build a page init script that suppresses browser-level touch escape and/or pinch gestures."""
    if not disable_escape_gestures and not disable_pinch_zoom:
        return None

    css_rules: list[str] = []
    js_parts: list[str] = []

    if disable_escape_gestures:
        css_rules.append("overscroll-behavior: none !important;")
        js_parts.append(
            "window.addEventListener('contextmenu', function(e) { e.preventDefault(); }, { capture: true });"
            "window.addEventListener('dragstart', function(e) { e.preventDefault(); }, { capture: true });"
        )

    if disable_pinch_zoom:
        css_rules.append("touch-action: pan-x pan-y !important;")
        js_parts.append(
            "window.addEventListener('touchmove', function(e) {"
            " if (e.touches && e.touches.length > 1) { e.preventDefault(); }"
            "}, { passive: false, capture: true });"
            "window.addEventListener('wheel', function(e) {"
            " if (e.ctrlKey) { e.preventDefault(); }"
            "}, { passive: false, capture: true });"
            "window.addEventListener('gesturestart', function(e) { e.preventDefault(); }, { passive: false, capture: true });"
        )

    css_text = f"html, body {{ {' '.join(css_rules)} }}"
    style_injector = (
        "var injectStyle = function() {"
        "  if (document.getElementById('__kiosk_gesture_lockdown_style')) return;"
        "  var s = document.createElement('style');"
        "  s.id = '__kiosk_gesture_lockdown_style';"
        f"  s.textContent = {json.dumps(css_text)};"
        "  (document.head || document.documentElement).appendChild(s);"
        "};"
        "if (document.readyState === 'loading') {"
        "  document.addEventListener('DOMContentLoaded', injectStyle, { once: true });"
        "} else {"
        "  injectStyle();"
        "}"
    )

    return f"(function(){{ {style_injector} {' '.join(js_parts)} }})();"


def _launch_browser_context(
    playwright,
    disable_escape_gestures: bool = True,
    disable_pinch_zoom: bool = True,
):
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    launch_args = [
        "--kiosk",
        "--start-fullscreen",
        "--noerrdialogs",
        "--disable-infobars",
        "--disable-session-crashed-bubble",
        "--no-first-run",
        "--no-default-browser-check",
        "--autoplay-policy=no-user-gesture-required",
        "--check-for-update-interval=31536000",
    ]
    if disable_escape_gestures:
        launch_args.append("--overscroll-history-navigation=0")
    if disable_pinch_zoom:
        launch_args.append("--disable-pinch")
    if BROWSER_CHANNEL.lower() == "msedge":
        launch_args.append("--edge-kiosk-type=fullscreen")

    common_kwargs = {
        "user_data_dir": str(BROWSER_PROFILE_DIR),
        "headless": False,
        "no_viewport": True,
        "args": launch_args,
        "ignore_default_args": ["--enable-automation"],
    }

    if BROWSER_CHANNEL:
        try:
            logger.info("Launching persistent kiosk browser with channel '%s'...", BROWSER_CHANNEL)
            return playwright.chromium.launch_persistent_context(
                channel=BROWSER_CHANNEL,
                **common_kwargs,
            )
        except PlaywrightError as exc:
            logger.warning(
                "Could not launch browser channel '%s' (%s); falling back to bundled Chromium.",
                BROWSER_CHANNEL,
                exc,
            )

    logger.info("Launching persistent kiosk browser with bundled Chromium...")
    return playwright.chromium.launch_persistent_context(**common_kwargs)


def _get_agent_version() -> str:
    """Return short git commit hash for diagnostics, or 'unknown' if unavailable."""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _close_extra_pages(context, primary_page) -> int:
    """Close any extra tabs/popups opened on top of the primary kiosk page."""
    closed = 0
    for other in list(context.pages):
        if other is primary_page:
            continue
        try:
            other.close()
            closed += 1
        except PlaywrightError:
            pass
    if closed:
        logger.info("Closed %d extra browser tab(s).", closed)
    return closed


def _get_visual_viewport_scale(page) -> float:
    """Return the browser's current visual viewport pinch-zoom scale (1.0 when unzoomed)."""
    try:
        val = page.evaluate(
            "() => (window.visualViewport && typeof window.visualViewport.scale === 'number')"
            " ? window.visualViewport.scale : 1"
        )
        return float(val) if val is not None else 1.0
    except (PlaywrightError, TypeError, ValueError):
        return 1.0


def _reset_browser_zoom(cdp, page) -> bool:
    """Reset browser visual viewport pinch-zoom back to 1.0 via CDP without reloading."""
    if cdp is None:
        return False
    try:
        cdp.send("Emulation.resetPageScaleFactor")
        if abs(_get_visual_viewport_scale(page) - 1.0) > 0.02:
            cdp.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})
        return True
    except PlaywrightError as exc:
        logger.warning("Failed to reset browser zoom via CDP: %s", exc)
        return False


def _ensure_browser_fullscreen(cdp) -> None:
    """Force true OS fullscreen via CDP in case Edge/Chromium ignores --start-fullscreen."""
    if cdp is None:
        return
    try:
        win = cdp.send("Browser.getWindowForTarget")
        window_id = win.get("windowId")
        current_state = (win.get("bounds") or {}).get("windowState")
        if window_id is not None and current_state != "fullscreen":
            cdp.send(
                "Browser.setWindowBounds",
                {"windowId": window_id, "bounds": {"windowState": "fullscreen"}},
            )
    except PlaywrightError as exc:
        logger.debug("Could not enforce fullscreen via CDP: %s", exc)


def _navigate_to_target(page, state_store: LocalStateStore, runtime_status: RuntimeStatus) -> None:
    target_url = (state_store.snapshot().get("target_url") or "").strip()
    url_to_open = target_url or _waiting_page_url()
    logger.info("Navigating kiosk browser to: %s", target_url or "[waiting screen]")
    try:
        page.goto(url_to_open, wait_until="load", timeout=45000)
        runtime_status.set(current_url=target_url if target_url else "")
    except PlaywrightError as exc:
        logger.warning("Navigation error for '%s': %s", url_to_open, exc)


def browser_supervisor_loop(
    state_store: LocalStateStore,
    runtime_status: RuntimeStatus,
    browser_actions: queue.Queue[str],
    stop_event: threading.Event,
) -> None:
    """Keep the kiosk browser running fullscreen, handling navigation, reloads, and crash recovery."""
    with sync_playwright() as playwright:
        while not stop_event.is_set():
            context = None
            try:
                snap = state_store.snapshot()
                disable_escape = bool(snap.get("disable_escape_gestures", True))
                disable_pinch = bool(snap.get("disable_pinch_zoom", True))

                context = _launch_browser_context(
                    playwright,
                    disable_escape_gestures=disable_escape,
                    disable_pinch_zoom=disable_pinch,
                )

                lockdown_js = _build_gesture_lockdown_js(disable_escape, disable_pinch)
                if lockdown_js:
                    context.add_init_script(lockdown_js)

                page = context.pages[0] if context.pages else context.new_page()

                cdp = None
                try:
                    cdp = context.new_cdp_session(page)
                except PlaywrightError as exc:
                    logger.warning("Could not open CDP session for fullscreen/zoom management: %s", exc)

                if disable_escape:
                    def _close_popup(new_page, primary=page):
                        if new_page is primary:
                            return
                        try:
                            new_page.close()
                            logger.info("Blocked popup/extra browser tab.")
                        except PlaywrightError:
                            pass

                    context.on("page", _close_popup)

                # Inject cached custom_js on every page load.
                page.on("load", lambda _p: _inject_custom_js(page, state_store))

                _navigate_to_target(page, state_store, runtime_status)
                _ensure_browser_fullscreen(cdp)
                try:
                    page.bring_to_front()
                except PlaywrightError:
                    pass
                set_windows_taskbar_visible(not disable_escape)
                last_taskbar_check_mono = time.monotonic()

                # Track the last input tick that was already followed by a load/reload so
                # an untouched kiosk does not reload repeatedly in a loop.
                init_input = get_windows_last_input_info()
                last_reloaded_input_tick: int | None = init_input[0] if init_input else None

                # Track pinch-zoom inactivity so zoomed pages snap back to 1.0x after delay.
                zoom_idle_since: float | None = None
                last_zoom_scale: float = 1.0
                last_zoom_input_tick: int | None = init_input[0] if init_input else None

                while not stop_event.is_set():
                    browser = context.browser
                    if (browser is not None and not browser.is_connected()) or page.is_closed():
                        raise PlaywrightError("Browser or page closed unexpectedly.")

                    snap_now = state_store.snapshot()
                    if disable_escape and (time.monotonic() - last_taskbar_check_mono) >= 5.0:
                        set_windows_taskbar_visible(False)
                        last_taskbar_check_mono = time.monotonic()

                    inactivity_min = max(0, int(snap_now.get("inactivity_reload_minutes", 10) or 0))
                    zoom_reset_sec = max(0, int(snap_now.get("zoom_reset_seconds", 30) or 0))
                    input_info = (
                        get_windows_last_input_info()
                        if (inactivity_min > 0 or (not disable_pinch and zoom_reset_sec > 0))
                        else None
                    )

                    # Check for user inactivity auto-reload (Windows touch/mouse/keyboard).
                    if inactivity_min > 0 and input_info is not None:
                        last_input_tick, idle_seconds = input_info
                        if (
                            last_input_tick != last_reloaded_input_tick
                            and idle_seconds >= inactivity_min * 60
                        ):
                            logger.info(
                                "No input detected for %d minute(s); auto-reloading kiosk...",
                                inactivity_min,
                            )
                            last_reloaded_input_tick = last_input_tick
                            browser_actions.put("reload")

                    # Check for pinch-zoom auto-reset when pinch-to-zoom is allowed.
                    if not disable_pinch and zoom_reset_sec > 0 and cdp is not None:
                        scale = _get_visual_viewport_scale(page)
                        if abs(scale - 1.0) > 0.02:
                            cur_tick = input_info[0] if input_info is not None else None
                            scale_changed = abs(scale - last_zoom_scale) > 0.01
                            input_changed = cur_tick is not None and cur_tick != last_zoom_input_tick
                            if zoom_idle_since is None or scale_changed or input_changed:
                                zoom_idle_since = time.monotonic()
                                last_zoom_scale = scale
                                last_zoom_input_tick = cur_tick
                            elif time.monotonic() - zoom_idle_since >= zoom_reset_sec:
                                logger.info(
                                    "Browser zoomed to %.2fx for %ds with no input; resetting zoom to 1.0x...",
                                    scale,
                                    zoom_reset_sec,
                                )
                                _reset_browser_zoom(cdp, page)
                                zoom_idle_since = None
                                last_zoom_scale = 1.0
                                last_zoom_input_tick = cur_tick
                        else:
                            zoom_idle_since = None
                            last_zoom_scale = 1.0

                    # Drain pending actions (priority: relaunch > navigate > reload).
                    action_to_run: str | None = None
                    while True:
                        try:
                            act = browser_actions.get_nowait()
                            if act == "relaunch":
                                action_to_run = "relaunch"
                            elif act == "navigate" and action_to_run != "relaunch":
                                action_to_run = "navigate"
                            elif act == "reload" and action_to_run not in ("relaunch", "navigate"):
                                action_to_run = "reload"
                        except queue.Empty:
                            break

                    if action_to_run == "relaunch":
                        logger.info("Relaunching kiosk browser to apply updated gesture lockdown settings...")
                        break
                    elif action_to_run == "navigate":
                        _close_extra_pages(context, page)
                        page.bring_to_front()
                        _navigate_to_target(page, state_store, runtime_status)
                        if not disable_pinch and cdp is not None:
                            _reset_browser_zoom(cdp, page)
                        zoom_idle_since = None
                        last_zoom_scale = 1.0
                        cur_input = get_windows_last_input_info()
                        if cur_input is not None:
                            last_reloaded_input_tick = cur_input[0]
                            last_zoom_input_tick = cur_input[0]
                    elif action_to_run == "reload":
                        _close_extra_pages(context, page)
                        page.bring_to_front()
                        target_url = (state_store.snapshot().get("target_url") or "").strip()
                        live_url = page.url or ""
                        if target_url and live_url != target_url:
                            logger.info("Reloading kiosk back to target_url: %s", target_url)
                            _navigate_to_target(page, state_store, runtime_status)
                        else:
                            logger.info("Reloading kiosk page (%s)...", live_url or target_url)
                            try:
                                page.reload(wait_until="load", timeout=45000)
                            except PlaywrightError as exc:
                                logger.warning("Reload error (%s); retrying navigation.", exc)
                                _navigate_to_target(page, state_store, runtime_status)
                        if not disable_pinch and cdp is not None:
                            _reset_browser_zoom(cdp, page)
                        zoom_idle_since = None
                        last_zoom_scale = 1.0
                        cur_input = get_windows_last_input_info()
                        if cur_input is not None:
                            last_reloaded_input_tick = cur_input[0]
                            last_zoom_input_tick = cur_input[0]

                    # Keep current_url fresh for heartbeats.
                    try:
                        live_url = page.url or ""
                        if not live_url.startswith("data:text/html"):
                            runtime_status.set(current_url=live_url)
                    except PlaywrightError:
                        pass

                    # Pump Playwright events briefly without busy-spinning.
                    try:
                        page.wait_for_timeout(1000)
                    except PlaywrightError:
                        raise

            except KeyboardInterrupt:
                stop_event.set()
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                logger.error("Browser crashed or closed (%s); relaunching in 3s...", exc)
                runtime_status.set(status="browser_error")
                stop_event.wait(3.0)
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    logger.info(
        "Starting Kiosk Agent (kiosk_id=%s, version=%s, server=%s)",
        KIOSK_ID or "UNSET",
        _get_agent_version(),
        SERVER_URL or "UNSET",
    )

    atexit.register(lambda: set_windows_taskbar_visible(True))
    minimize_own_console_window()

    state_store = LocalStateStore(STATE_FILE)
    initial_state = state_store.snapshot()
    apply_windows_gesture_policies(bool(initial_state.get("disable_escape_gestures", True)))
    apply_windows_oobe_suppression()
    apply_windows_power_settings()
    apply_windows_update_policies()
    sync_windows_shutdown_task(initial_state.get("shutdown_time_today"))

    runtime_status = RuntimeStatus()
    browser_actions: queue.Queue[str] = queue.Queue()
    stop_event = threading.Event()

    heartbeat_thread = threading.Thread(
        target=heartbeat_loop,
        args=(state_store, runtime_status, browser_actions, stop_event),
        name="heartbeat-loop",
        daemon=True,
    )

    heartbeat_thread.start()

    try:
        browser_supervisor_loop(state_store, runtime_status, browser_actions, stop_event)
    except KeyboardInterrupt:
        logger.info("Shutting down Kiosk Agent (KeyboardInterrupt).")
    finally:
        stop_event.set()
        set_windows_taskbar_visible(True)


if __name__ == "__main__":
    main()
