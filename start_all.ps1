# Restart the server side for local testing: stop mcp-guest, token-server and the agent if they
# run, then start each one in its own PowerShell window. robot-client is left alone (it needs the
# mic and speaker: start it yourself with `cd robot-client; python client.py`).
#
#   powershell -File d:\receptionist_robot\start_all.ps1

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

function Stop-Tree([int]$procId, [string]$what) {
    Write-Host "Stopping $what (PID $procId)"
    # /T: the agent's job processes and uvicorn's children go too. /F: console processes ignore a
    # polite close. A running conversation loses its last memory batch: stop between sessions.
    # "not found" just means it went with its parent's tree.
    & cmd /c "taskkill /T /F /PID $procId >nul 2>&1"
}

# mcp-guest and token-server: whoever listens on their port.
foreach ($svc in @(@{Port = 8001; Name = "mcp-guest"}, @{Port = 8000; Name = "token-server"})) {
    $conns = Get-NetTCPConnection -LocalPort $svc.Port -State Listen -ErrorAction SilentlyContinue
    foreach ($procId in ($conns.OwningProcess | Sort-Object -Unique)) {
        Stop-Tree $procId $svc.Name
    }
}

# The agent listens on no fixed port: find the worker by its script name.
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match '\bagent\.py\b' } |
    ForEach-Object { Stop-Tree $_.ProcessId "agent" }

$logs = Join-Path $root "logs"
New-Item -ItemType Directory -Force $logs | Out-Null

# The windows this script opened last time: close them, or they pile up. By PID: in Windows
# Terminal a tab's title doesn't belong to its powershell.exe.
$pidFile = Join-Path $logs "windows.pid"
if (Test-Path $pidFile) {
    foreach ($procId in Get-Content $pidFile) {
        $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -eq "powershell") { Stop-Tree $procId "old window" }
    }
    Remove-Item $pidFile
}

Start-Sleep -Seconds 2  # let the ports and the LiveKit worker registration go

function Start-Window([string]$title, [string]$dir, [string]$cmd, [string]$log) {
    # UTF-8: a new console is cp1252, and a Vietnamese log line would crash the logging.
    # Unbuffered: the log file follows the window. "$_" turns stderr lines into plain text.
    $logPath = Join-Path $logs $log
    $script = "`$Host.UI.RawUI.WindowTitle = '$title'; " +
        "`$env:PYTHONUTF8 = '1'; `$env:PYTHONUNBUFFERED = '1'; " +
        "Set-Location '$(Join-Path $root $dir)'; " +
        "& '$python' $cmd 2>&1 | ForEach-Object { `"`$_`" } | Tee-Object -FilePath '$logPath'"
    # Encoded: Start-Process would strip the quotes inside a plain -Command.
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script))
    $proc = Start-Process powershell -PassThru -ArgumentList @("-NoExit", "-NoProfile", "-EncodedCommand", $encoded)
    Add-Content $pidFile $proc.Id
    Write-Host "Started $title (log: logs\$log)"
}

Start-Window "mcp-guest :8001" "mcp-guest" "server.py" "mcp-guest.log"
Start-Window "token-server :8000" "token-server" "-m uvicorn main:app --host 0.0.0.0 --port 8000" "token-server.log"
Start-Sleep -Seconds 3  # the agent calls mcp-guest when a session starts
Start-Window "agent" "agent" "agent.py dev" "agent.log"
