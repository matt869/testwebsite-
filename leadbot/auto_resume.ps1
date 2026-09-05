# Keep the leadbot scraper running, always.
#
# Registered under the HKCU "Run" key, so Windows starts it at every logon:
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File auto_resume.ps1
#
# This is a WATCHDOG LOOP, not a one-shot launcher. Logon-only starting left the
# scraper dead for days whenever it was killed mid-session (session teardown does
# exactly that). Checking on an interval means a death costs minutes instead.
#
# Layered so each failure mode is covered:
#   this watchdog   - restarts the supervisor if it dies mid-session
#   HKCU Run key    - restarts this watchdog after a reboot/logon
#   supervisor      - restarts the scraper whenever it exits, rolls part files,
#                     and with --keep-alive idles instead of quitting when the
#                     search list is exhausted (so an expanded searches.txt is
#                     picked up on its own)
#   scraper         - fsyncs every row + saves progress, so nothing is ever lost
#
# Single-instance: exits immediately if another watchdog is already looping, so
# logging in again (or running it by hand) never stacks up duplicates.

param([int]$CheckSeconds = 300)

$ErrorActionPreference = 'SilentlyContinue'
$root = 'C:\Users\profe\leadbot'
$checkSeconds = $CheckSeconds
$logFile = Join-Path $root 'data\watchdog.log'

function Write-Log($msg) {
    $line = "{0}  [watchdog] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -Path $logFile -Value $line -Encoding utf8
}

# --- single instance -------------------------------------------------------
# A named mutex, NOT a command-line scan. Matching processes whose command line
# contains "auto_resume.ps1" also matched any shell or editor that merely
# MENTIONED the file, which silently stopped the real watchdog from ever
# starting. A mutex is held by exactly one live process and cannot false-match.
# NOTE: New-Object cannot bind the `out bool createdNew` argument through a
# [ref] - it silently reported "created" for BOTH instances, so a duplicate
# watchdog got through. Acquiring with WaitOne(0) is the reliable try-lock.
$me = $PID
$mutex = New-Object System.Threading.Mutex($false, 'Local\LeadbotWatchdog')
if (-not $mutex.WaitOne(0)) { exit 0 }   # another watchdog already owns it

Write-Log "watchdog started (pid $me); checking every ${checkSeconds}s"

while ($true) {
    $sup = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -like '*supervisor.py*' }

    if (-not $sup) {
        Write-Log 'supervisor not running - starting it'
        # --out is the BASE name: the supervisor resolves the newest _partN
        # itself and rolls to the next when one fills up. Naming a part file
        # here is what used to go stale after every roll.
        Start-Process -FilePath "$root\.venv\Scripts\pythonw.exe" `
            -ArgumentList '-X', 'utf8', 'supervisor.py', `
                          '--out', 'data/leads3.csv', `
                          '--workers', '64', `
                          '--keep-alive' `
            -WorkingDirectory $root -WindowStyle Hidden
    }

    Start-Sleep -Seconds $checkSeconds
}
