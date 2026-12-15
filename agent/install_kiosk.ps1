<#
.SYNOPSIS
    Automated installer for the Kiosk Manager Windows Agent.

.DESCRIPTION
    Installs Git and Python 3.11+ (via winget if missing), clones or updates
    kiosk-manager into C:\kiosk-manager, sets up the Python virtual environment,
    creates agent\.env, and registers the "Kiosk Manager Agent" Windows Task
    Scheduler job to auto-start on logon.

.EXAMPLE
    # One-liner on a fresh Windows 10/11 kiosk (run PowerShell as Administrator):
    irm https://raw.githubusercontent.com/DenRosl/kiosk-manager/main/agent/install_kiosk.ps1 | iex

.EXAMPLE
    # Remote one-liner with pre-filled server URL and API key:
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/DenRosl/kiosk-manager/main/agent/install_kiosk.ps1))) -ServerUrl "https://kiosk-manager-xxxx.onrender.com" -ApiKey "YOUR_KEY"

.EXAMPLE
    # Pre-fill server URL and API key (e.g., from a USB stick across 15-20 kiosks):
    .\install_kiosk.ps1 -ServerUrl "https://kiosk-manager-xxxx.onrender.com" -ApiKey "YOUR_KEY"

.EXAMPLE
    # Install in safe dry-run test mode:
    .\install_kiosk.ps1 -DryRun

.EXAMPLE
    # Uninstall the scheduled task (and optionally remove files):
    .\install_kiosk.ps1 -Uninstall
#>

[CmdletBinding()]
param(
    [string]$RepoUrl = "https://github.com/DenRosl/kiosk-manager.git",
    [string]$InstallDir = "C:\kiosk-manager",
    [string]$TaskName = "Kiosk Manager Agent",
    [string]$ShutdownTaskName = "Kiosk Manager Shutdown",
    [string]$ServerUrl = "",
    [string]$KioskId = "",
    [string]$ApiKey = "",
    [string]$BrowserChannel = "msedge",
    [string]$TaskUser = "",
    [switch]$SkipAutoLogon,
    [switch]$DryRun,
    [switch]$NoLaunch,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok([string]$Message) {
    Write-Host "    [OK] $Message" -ForegroundColor Green
}

function Write-Warn([string]$Message) {
    Write-Host "    [WARN] $Message" -ForegroundColor Yellow
}

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Refresh-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $combined = @($machinePath, $userPath) | Where-Object { $_ }
    $env:Path = $combined -join ";"
}

function Find-PythonExe {
    $candidates = @("py", "python", "python3")
    foreach ($cmd in $candidates) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if (-not $found) { continue }
        # Skip the Microsoft Store alias stub
        if ($found.Source -like "*\WindowsApps\*") { continue }

        try {
            if ($cmd -eq "py") {
                $ver = & py -3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
                $exe = & py -3 -c "import sys; print(sys.executable)" 2>$null
            } else {
                $ver = & $found.Source -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
                $exe = & $found.Source -c "import sys; print(sys.executable)" 2>$null
            }
            if ($ver -match "^(\d+)\.(\d+)$") {
                $major = [int]$Matches[1]
                $minor = [int]$Matches[2]
                if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                    return $exe.Trim()
                }
            }
        } catch {
            continue
        }
    }

    # Check common install locations as a fallback
    $globPaths = @(
        "$env:LocalAppData\Programs\Python\Python31*\python.exe",
        "C:\Program Files\Python31*\python.exe"
    )
    foreach ($pattern in $globPaths) {
        $foundFiles = Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
        foreach ($m in $foundFiles) {
            return [string]$m.FullName
        }
    }

    return $null
}

function Ensure-Winget {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is not available on this PC. Please install Git and Python 3.11+ manually, then re-run this script."
    }
}

function Ensure-Git {
    if (Get-Command git -ErrorAction SilentlyContinue) {
        Write-Ok "Git found: $((Get-Command git).Source)"
        return
    }

    Write-Step "Installing Git via winget..."
    Ensure-Winget
    & winget install --id Git.Git --exact --silent --accept-package-agreements --accept-source-agreements | Out-Host
    Refresh-SessionPath

    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        $defaultGit = "C:\Program Files\Git\cmd"
        if (Test-Path "$defaultGit\git.exe") {
            $env:Path = "$defaultGit;$env:Path"
        }
    }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        throw "Git was installed but is not yet on PATH. Close and reopen PowerShell as Administrator, then re-run."
    }
    Write-Ok "Git installed."
}

function Ensure-Python {
    $py = Find-PythonExe
    if ($py) {
        Write-Ok "Python 3.11+ found: $py"
        return [string]$py
    }

    Write-Step "Installing Python 3.11 via winget..."
    Ensure-Winget
    & winget install --id Python.Python.3.11 --exact --silent --accept-package-agreements --accept-source-agreements | Out-Host
    Refresh-SessionPath

    $py = Find-PythonExe
    if (-not $py) {
        throw "Python 3.11 was installed but could not be located yet. Close and reopen PowerShell as Administrator, then re-run."
    }
    Write-Ok "Python 3.11+ installed: $py"
    return [string]$py
}

function Read-ExistingEnv([string]$Path) {
    $map = @{}
    if (-not (Test-Path $Path)) { return $map }
    foreach ($line in Get-Content -Path $Path -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $idx = $trimmed.IndexOf("=")
        if ($idx -gt 0) {
            $k = $trimmed.Substring(0, $idx).Trim()
            $v = $trimmed.Substring($idx + 1).Trim()
            $map[$k] = $v
        }
    }
    return $map
}

function Prompt-WithDefault([string]$Label, [string]$DefaultValue, [switch]$Required) {
    while ($true) {
        if ($DefaultValue) {
            $inputVal = Read-Host "$Label [$DefaultValue]"
            if ([string]::IsNullOrWhiteSpace($inputVal)) {
                $inputVal = $DefaultValue
            }
        } else {
            $inputVal = Read-Host $Label
        }
        $inputVal = $inputVal.Trim()
        if ($Required -and [string]::IsNullOrWhiteSpace($inputVal)) {
            Write-Warn "This value is required."
            continue
        }
        return $inputVal
    }
}

# ---------------------------------------------------------------------------
# Require Administrator Privileges
# ---------------------------------------------------------------------------

if (-not (Test-IsAdmin)) {
    Write-Host ""
    Write-Host "ERROR: Please run this script from an Administrator PowerShell window." -ForegroundColor Red
    Write-Host "Right-click the Start button -> Terminal (Admin) or Windows PowerShell (Admin), then re-run." -ForegroundColor Yellow
    exit 1
}

# ---------------------------------------------------------------------------
# Uninstall Mode
# ---------------------------------------------------------------------------

if ($Uninstall) {
    Write-Step "Uninstalling Kiosk Manager Agent..."
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Ok "Removed scheduled task '$TaskName'."
    } else {
        Write-Warn "Scheduled task '$TaskName' was not found."
    }

    $existingShutdownTask = Get-ScheduledTask -TaskName $ShutdownTaskName -ErrorAction SilentlyContinue
    if ($existingShutdownTask) {
        Unregister-ScheduledTask -TaskName $ShutdownTaskName -Confirm:$false
        Write-Ok "Removed scheduled task '$ShutdownTaskName'."
    }

    # Restore Windows touch, Edge gesture, and post-update OOBE defaults if modified by kiosk_agent.py
    $gesturePolicies = @(
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\EdgeUI"; Name = "AllowEdgeSwipe"; Default = 1 },
        @{ Path = "HKCU:\Control Panel\Desktop"; Name = "TouchGestureSetting"; Default = 1 },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Edge"; Name = "KioskSwipeGesturesEnabled"; Default = 1 },
        @{ Path = "HKCU:\Software\Microsoft\Windows\CurrentVersion\UserProfileEngagement"; Name = "ScoobeSystemSettingEnabled"; Default = 1 },
        @{ Path = "HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager"; Name = "SubscribedContent-310093Enabled"; Default = 1 },
        @{ Path = "HKCU:\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager"; Name = "SubscribedContent-338389Enabled"; Default = 1 },
        @{ Path = "HKCU:\Software\Microsoft\Windows\CurrentVersion\PushNotifications"; Name = "ToastEnabled"; Default = 1 },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent"; Name = "DisableSoftLanding"; Default = 0 },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent"; Name = "DisableWindowsConsumerFeatures"; Default = 0 }
    )
    $restoredAny = $false
    foreach ($policy in $gesturePolicies) {
        if (Test-Path $policy.Path) {
            $prop = Get-ItemProperty -Path $policy.Path -Name $policy.Name -ErrorAction SilentlyContinue
            if ($null -ne $prop) {
                Set-ItemProperty -Path $policy.Path -Name $policy.Name -Value $policy.Default -Type DWord -ErrorAction SilentlyContinue
                $restoredAny = $true
            }
        }
    }
    if ($restoredAny) {
        Write-Ok "Restored Windows touch, Edge gesture, and post-update OOBE defaults (sign out or reboot to fully apply)."
    }

    # Remove Windows Update download-only policy overrides if set by kiosk_agent.py
    $wuPolicies = @(
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"; Name = "NoAutoUpdate" },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"; Name = "AUOptions" },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"; Name = "NoAutoRebootWithLoggedOnUsers" },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate"; Name = "DeferFeatureUpdates" },
        @{ Path = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate"; Name = "DeferFeatureUpdatesPeriodInDays" }
    )
    $removedWu = $false
    foreach ($policy in $wuPolicies) {
        if (Test-Path $policy.Path) {
            $prop = Get-ItemProperty -Path $policy.Path -Name $policy.Name -ErrorAction SilentlyContinue
            if ($null -ne $prop) {
                Remove-ItemProperty -Path $policy.Path -Name $policy.Name -ErrorAction SilentlyContinue
                $removedWu = $true
            }
        }
    }
    if ($removedWu) {
        Write-Ok "Restored default Windows Update policy."
    }

    # Ensure the Windows taskbar is visible in case the agent was forcefully terminated
    try {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class KioskTaskbarHelper {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern IntPtr FindWindowW(string lpClassName, string lpWindowName);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern IntPtr FindWindowExW(IntPtr hwndParent, IntPtr hwndChildAfter, string lpszClass, string lpszWindow);
    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@ -ErrorAction SilentlyContinue
        $tray = [KioskTaskbarHelper]::FindWindowW("Shell_TrayWnd", $null)
        if ($tray -ne [IntPtr]::Zero) { [void][KioskTaskbarHelper]::ShowWindow($tray, 5) }
        $sec = [IntPtr]::Zero
        while ($true) {
            $sec = [KioskTaskbarHelper]::FindWindowExW([IntPtr]::Zero, $sec, "Shell_SecondaryTrayWnd", $null)
            if ($sec -eq [IntPtr]::Zero) { break }
            [void][KioskTaskbarHelper]::ShowWindow($sec, 5)
        }
    } catch {
        # Best effort; restarting explorer.exe or signing out also restores the taskbar
    }

    if (Test-Path $InstallDir) {
        $removeFiles = Read-Host "Also delete $InstallDir? (y/N)"
        if ($removeFiles -match "^[yY]") {
            Remove-Item -Path $InstallDir -Recurse -Force
            Write-Ok "Deleted $InstallDir."
        } else {
            Write-Ok "Kept files in $InstallDir."
        }
    }

    Write-Host ""
    Write-Host "Uninstall complete." -ForegroundColor Green
    exit 0
}

# ---------------------------------------------------------------------------
# Install / Update Flow
# ---------------------------------------------------------------------------

Write-Host ""
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  Kiosk Manager - Windows Agent Installer" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan

Write-Step "Checking prerequisites (Git & Python 3.11+)..."
Ensure-Git
$pythonExe = Ensure-Python

Write-Step "Cloning or updating repository in $InstallDir..."
if (Test-Path (Join-Path $InstallDir ".git")) {
    Push-Location $InstallDir
    try {
        & git pull --ff-only
        if ($LASTEXITCODE -ne 0) { throw "git pull failed (exit code $LASTEXITCODE)." }
        Write-Ok "Updated existing repository in $InstallDir."
    } finally {
        Pop-Location
    }
} elseif (Test-Path $InstallDir) {
    throw "$InstallDir already exists but is not a git repository. Please move/remove it or pass -InstallDir."
} else {
    & git clone $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { throw "git clone failed (exit code $LASTEXITCODE)." }
    Write-Ok "Cloned repository into $InstallDir."
}

$agentDir = Join-Path $InstallDir "agent"
$venvDir = Join-Path $agentDir ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
$requirementsPath = Join-Path $agentDir "requirements.txt"

Write-Step "Setting up Python virtual environment and dependencies..."
if (-not (Test-Path $venvPython)) {
    & $pythonExe -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment (exit code $LASTEXITCODE)." }
    Write-Ok "Created virtual environment at $venvDir."
} else {
    Write-Ok "Using existing virtual environment at $venvDir."
}

& $venvPython -m pip install --upgrade pip --quiet
& $venvPython -m pip install -r $requirementsPath
if ($LASTEXITCODE -ne 0) { throw "pip install failed (exit code $LASTEXITCODE)." }
Write-Ok "Installed Python dependencies."

if ([string]::IsNullOrWhiteSpace($BrowserChannel)) {
    Write-Step "Installing Playwright bundled Chromium..."
    & $venvPython -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw "playwright install chromium failed (exit code $LASTEXITCODE)." }
    Write-Ok "Installed bundled Chromium."
} else {
    Write-Ok "Using system browser channel '$BrowserChannel' (default: Microsoft Edge)."
}

# ---------------------------------------------------------------------------
# Configure agent\.env
# ---------------------------------------------------------------------------

Write-Step "Configuring agent\.env..."
$envPath = Join-Path $agentDir ".env"
$existingEnv = Read-ExistingEnv $envPath

$defaultServerUrl = if ($ServerUrl) { $ServerUrl } elseif ($existingEnv["SERVER_URL"]) { $existingEnv["SERVER_URL"] } else { "" }
$sanitizedHost = ($env:COMPUTERNAME.ToLower() -replace "[^a-z0-9_-]", "-")
$defaultKioskId = if ($KioskId) { $KioskId } elseif ($existingEnv["KIOSK_ID"]) { $existingEnv["KIOSK_ID"] } else { $sanitizedHost }
$defaultApiKey = if ($ApiKey) { $ApiKey } elseif ($existingEnv["AGENT_API_KEY"]) { $existingEnv["AGENT_API_KEY"] } else { "" }

if (-not $ServerUrl) {
    while ($true) {
        $ServerUrl = Prompt-WithDefault -Label "Render Server URL (e.g. https://kiosk-manager-xxxx.onrender.com)" -DefaultValue $defaultServerUrl -Required
        $ServerUrl = $ServerUrl.TrimEnd("/")
        if ($ServerUrl -match "^https?://") { break }
        Write-Warn "Server URL must start with http:// or https://"
    }
} else {
    $ServerUrl = $ServerUrl.Trim().TrimEnd("/")
}

if (-not $KioskId) {
    while ($true) {
        $KioskId = Prompt-WithDefault -Label "Kiosk ID (letters, numbers, dashes, underscores)" -DefaultValue $defaultKioskId -Required
        if ($KioskId -match "^[A-Za-z0-9_-]{1,128}$") { break }
        Write-Warn "Kiosk ID may only contain letters, numbers, dashes, or underscores."
    }
}

if (-not $ApiKey) {
    $ApiKey = Prompt-WithDefault -Label "AGENT_API_KEY (from Render Environment tab)" -DefaultValue $defaultApiKey -Required
}

$envLines = @(
    "# Generated by install_kiosk.ps1",
    "SERVER_URL=$ServerUrl",
    "KIOSK_ID=$KioskId",
    "AGENT_API_KEY=$ApiKey",
    "BROWSER_CHANNEL=$BrowserChannel"
)

if ($DryRun) {
    $envLines += @(
        "",
        "# Dry-run test mode (remove these 2 lines for production)",
        "DRY_RUN_POWER=true",
        "HEARTBEAT_INTERVAL_SEC=15"
    )
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllLines($envPath, $envLines, $utf8NoBom)
Write-Ok "Wrote $envPath."

# ---------------------------------------------------------------------------
# Register Windows Task Scheduler Auto-Start Task
# ---------------------------------------------------------------------------

Write-Step "Registering Windows Task Scheduler task '$TaskName'..."
$targetUser = if ($TaskUser) { $TaskUser } else { "$env:USERDOMAIN\$env:USERNAME" }
$startBat = Join-Path $agentDir "start_kiosk.bat"

$action = New-ScheduledTaskAction -Execute $startBat -WorkingDirectory $InstallDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $targetUser
$principal = New-ScheduledTaskPrincipal -UserId $targetUser -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Starts the Kiosk Manager agent in fullscreen kiosk mode at user logon." `
    -Force | Out-Null

Write-Ok "Registered scheduled task '$TaskName' for user '$targetUser'."

# ---------------------------------------------------------------------------
# Power Settings (Never Sleep / Never Turn Off Display) & Auto-Logon Check
# ---------------------------------------------------------------------------

if (-not $DryRun) {
    Write-Step "Configuring power settings (never sleep / never turn off display)..."
    & powercfg /change monitor-timeout-ac 0
    & powercfg /change monitor-timeout-dc 0
    & powercfg /change standby-timeout-ac 0
    & powercfg /change standby-timeout-dc 0
    & powercfg /change hibernate-timeout-ac 0
    & powercfg /change hibernate-timeout-dc 0
    Write-Ok "Set display, sleep, and hibernate timeouts to Never."

    if (-not $SkipAutoLogon) {
        Write-Step "Checking Windows Auto-Logon..."
        $winlogonPath = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
        $winlogon = Get-ItemProperty -Path $winlogonPath -ErrorAction SilentlyContinue
        $autoEnabled = ($winlogon.AutoAdminLogon -eq "1") -and (-not [string]::IsNullOrWhiteSpace($winlogon.DefaultUserName))

        if ($autoEnabled) {
            Write-Ok "Windows Auto-Logon is already enabled for '$($winlogon.DefaultUserName)'."
        } else {
            Write-Warn "Windows Auto-Logon is NOT currently enabled (required so reboots boot straight to the kiosk)."
            $enableAuto = Read-Host "Enable Windows Auto-Logon for '$targetUser' now? (Y/n)"
            if ([string]::IsNullOrWhiteSpace($enableAuto) -or $enableAuto -match "^[yY]") {
                $logonDomain = $env:USERDOMAIN
                $logonUser = $env:USERNAME
                if ($targetUser -match "^([^\\]+)\\(.+)$") {
                    $logonDomain = $Matches[1]
                    $logonUser = $Matches[2]
                } elseif ($targetUser) {
                    $logonUser = $targetUser
                }

                $secPwd = Read-Host "Enter Windows password for '$logonDomain\$logonUser' (leave blank if passwordless)" -AsSecureString
                $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secPwd)
                try {
                    $plainPwd = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
                } finally {
                    [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
                }

                # Ensure Windows 11 does not require Windows Hello PIN over password auto-logon
                $pwLessPath = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device"
                if (Test-Path $pwLessPath) {
                    Set-ItemProperty -Path $pwLessPath -Name "DevicePasswordLessBuildVersion" -Value 0 -Type DWord -ErrorAction SilentlyContinue
                }

                Set-ItemProperty -Path $winlogonPath -Name "AutoAdminLogon" -Value "1" -Type String
                Set-ItemProperty -Path $winlogonPath -Name "DefaultDomainName" -Value $logonDomain -Type String
                Set-ItemProperty -Path $winlogonPath -Name "DefaultUserName" -Value $logonUser -Type String
                if ([string]::IsNullOrEmpty($plainPwd)) {
                    Remove-ItemProperty -Path $winlogonPath -Name "DefaultPassword" -ErrorAction SilentlyContinue
                } else {
                    Set-ItemProperty -Path $winlogonPath -Name "DefaultPassword" -Value $plainPwd -Type String
                }
                $plainPwd = $null
                Write-Ok "Enabled Windows Auto-Logon for '$logonDomain\$logonUser'."
            } else {
                Write-Warn "Skipped Auto-Logon setup. You can enable it later via Sysinternals Autologon or netplwiz."
            }
        }
    }
}

# ---------------------------------------------------------------------------
# Finish & Optional Immediate Launch
# ---------------------------------------------------------------------------

Write-Host ""
Write-Host "Installation complete!" -ForegroundColor Green
Write-Host "  Install Dir : $InstallDir"
Write-Host "  Kiosk ID    : $KioskId"
Write-Host "  Server URL  : $ServerUrl"
Write-Host "  Task Name   : $TaskName (At logon for $targetUser)"
if ($DryRun) {
    Write-Host "  Mode        : DRY-RUN TEST MODE (no real shutdown/reboot)" -ForegroundColor Yellow
}

if (-not $NoLaunch) {
    Write-Host ""
    $launchNow = Read-Host "Launch the kiosk agent now? (Y/n)"
    if ([string]::IsNullOrWhiteSpace($launchNow) -or $launchNow -match "^[yY]") {
        Write-Step "Starting Kiosk Manager Agent..."
        Start-Process -FilePath $venvPython -ArgumentList "`"$(Join-Path $agentDir 'kiosk_agent.py')`"" -WorkingDirectory $InstallDir
        Write-Ok "Agent launched! Check $ServerUrl in ~15-30 seconds."
    }
}
