param(
    [string]$DataDir = "data"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path (Join-Path $projectRoot $DataDir) "remote-console.pid"

if (-not (Test-Path -LiteralPath $pidFile)) {
    Write-Host "Remote Console is not running (PID file is missing)."
    exit 0
}

$servicePid = [int](Get-Content -LiteralPath $pidFile -Raw).Trim()
$processInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $servicePid" `
    -ErrorAction SilentlyContinue
if ($processInfo -and $processInfo.CommandLine -notmatch "remote_console") {
    throw "Refusing to stop PID $servicePid because it is not the Remote Console process."
}

if ($processInfo) {
    Stop-Process -Id $servicePid -Force
    Start-Sleep -Milliseconds 500
    Write-Host "Remote Console stopped (PID $servicePid)."
} else {
    Write-Host "Remote Console process is already stopped."
}
Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue

