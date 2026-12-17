param(
    [int]$Port = 8000,
    [string]$DataDir = "data"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot

$resolvedData = Join-Path $projectRoot $DataDir
New-Item -ItemType Directory -Force -Path $resolvedData | Out-Null
$logDir = Join-Path $resolvedData "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$pidFile = Join-Path $resolvedData "remote-console.pid"

if (Test-Path -LiteralPath $pidFile) {
    $existingPid = [int](Get-Content -LiteralPath $pidFile -Raw).Trim()
    $existing = Get-Process -Id $existingPid -ErrorAction SilentlyContinue
    if ($existing -and $existing.ProcessName -match "^python") {
        Write-Host "Remote Console is already running (PID $existingPid)."
        exit 0
    }
    Remove-Item -LiteralPath $pidFile -Force
}

uv sync --link-mode copy
if ($LASTEXITCODE -ne 0) {
    throw "uv sync failed."
}

$python = Join-Path $projectRoot ".venv\Scripts\python.exe"
$stdoutLog = Join-Path $logDir "server.stdout.log"
$stderrLog = Join-Path $logDir "server.stderr.log"
$arguments = @(
    "-m", "remote_console",
    "serve",
    "--host", "127.0.0.1",
    "--port", "$Port",
    "--data-dir", $resolvedData,
    "--cwd", $projectRoot,
    "--log-level", "info",
    "--no-access-log"
)
$process = Start-Process `
    -FilePath $python `
    -ArgumentList $arguments `
    -WorkingDirectory $projectRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -PassThru
Set-Content -LiteralPath $pidFile -Value $process.Id -Encoding ascii

$healthy = $false
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Milliseconds 400
    if ($process.HasExited) {
        break
    }
    try {
        $response = Invoke-WebRequest -UseBasicParsing `
            -Uri "http://127.0.0.1:$Port/api/health" `
            -TimeoutSec 2
        if ($response.StatusCode -eq 200) {
            $healthy = $true
            break
        }
    } catch {
        # The service may still be importing modules.
    }
}

if (-not $healthy) {
    Write-Host "Remote Console failed to start. Recent errors:"
    if (Test-Path -LiteralPath $stderrLog) {
        Get-Content -LiteralPath $stderrLog -Tail 40
    }
    exit 1
}

Write-Host "Remote Console started (PID $($process.Id))."
Write-Host "Local health: http://127.0.0.1:$Port/api/health"
Write-Host "Logs: $logDir"

