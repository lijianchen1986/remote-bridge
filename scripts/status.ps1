param(
    [int]$Port = 8000,
    [string]$DataDir = "data"
)

$projectRoot = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path (Join-Path $projectRoot $DataDir) "remote-console.pid"

if (Test-Path -LiteralPath $pidFile) {
    $servicePid = (Get-Content -LiteralPath $pidFile -Raw).Trim()
    $process = Get-Process -Id $servicePid -ErrorAction SilentlyContinue
    if ($process) {
        Write-Host "PID: $servicePid"
    } else {
        Write-Host "PID file exists, but the process is not running."
    }
} else {
    Write-Host "No PID file."
}

try {
    $response = Invoke-WebRequest -UseBasicParsing `
        -Uri "http://127.0.0.1:$Port/api/health" `
        -TimeoutSec 3
    Write-Host "Health: $($response.Content)"
} catch {
    Write-Host "Health check failed: $($_.Exception.Message)"
    exit 1
}

