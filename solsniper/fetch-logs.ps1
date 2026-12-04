<#
.SYNOPSIS
  Pulls solsniper logs from the server down to this PC.

.DESCRIPTION
  Two sources, because they contain different things:

    sniper.log    - the bot's own log: launches seen, evaluations, gate
                    verdicts, exits, websocket trouble. This is the one you
                    usually want.
    docker.log    - whatever the container wrote to stdout, including startup
                    failures that happen before the bot's logger exists.

  Fetched over HTTP where possible (no auth prompt, works from anywhere on the
  tailnet) and falls back to scp.

  Note: pull-from-server.ps1 deliberately excludes *.log, so it will never
  bring these down. That exclusion is correct - logs are large and churn - so
  this script exists alongside it rather than changing it.

.EXAMPLE
  ./fetch-logs.ps1                      # last 5000 lines to ./logs-export/
  ./fetch-logs.ps1 -Lines 20000
  ./fetch-logs.ps1 -Level ERROR         # only errors
  ./fetch-logs.ps1 -Grep websocket      # only matching lines
  ./fetch-logs.ps1 -Full                # whole file via scp, not the tail
#>
param(
  [int]$Lines = 5000,
  [string]$Level = "",
  [string]$Grep = "",
  [switch]$Full,
  [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"

$Server    = "luis@100.87.156.88"
$Host_     = "100.87.156.88"
$Port      = 8801
$RemoteDir = "/opt/homelab/solsniper"

if (-not $OutDir) { $OutDir = Join-Path $PSScriptRoot "logs-export" }
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"

# --- 1. The bot's own log ---------------------------------------------
$appLog = Join-Path $OutDir "sniper-$stamp.log"

if ($Full) {
  Write-Host "==> Copying the complete log file via scp..." -ForegroundColor Cyan
  & scp "${Server}:${RemoteDir}/logs/sniper.log" $appLog
  if ($LASTEXITCODE -ne 0) { throw "scp failed" }
} else {
  $qs = "lines=$Lines"
  if ($Level) { $qs += "&level=$([uri]::EscapeDataString($Level))" }
  if ($Grep)  { $qs += "&grep=$([uri]::EscapeDataString($Grep))" }
  $url = "http://${Host_}:${Port}/api/logs?$qs"
  Write-Host "==> GET $url" -ForegroundColor Cyan
  try {
    Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 60 -OutFile $appLog
  } catch {
    Write-Host "!! HTTP failed ($($_.Exception.Message)); falling back to scp" -ForegroundColor Yellow
    & scp "${Server}:${RemoteDir}/logs/sniper.log" $appLog
    if ($LASTEXITCODE -ne 0) { throw "both HTTP and scp failed" }
  }
}

# --- 2. Container stdout ---------------------------------------------
# Catches anything that died before the bot's own logger was running.
$dockerLog = Join-Path $OutDir "docker-$stamp.log"
Write-Host "==> Fetching container stdout..." -ForegroundColor Cyan
try {
  & ssh $Server "cd $RemoteDir && docker compose logs --no-color --tail=$Lines" `
    | Out-File -FilePath $dockerLog -Encoding utf8
} catch {
  Write-Host "!! Could not fetch docker logs (needs ssh auth). Skipping." -ForegroundColor Yellow
  $dockerLog = $null
}

# --- summary ----------------------------------------------------------
Write-Host ""
foreach ($f in @($appLog, $dockerLog)) {
  if ($f -and (Test-Path $f)) {
    $n = (Get-Content $f | Measure-Object -Line).Lines
    $kb = [math]::Round((Get-Item $f).Length / 1KB, 1)
    Write-Host ("  {0,-42} {1,7} lines  {2,8} KB" -f (Split-Path $f -Leaf), $n, $kb)
  }
}
Write-Host ""
Write-Host "Saved to $OutDir" -ForegroundColor Green

# Surface the things worth reading first.
if (Test-Path $appLog) {
  $body = Get-Content $appLog
  $warn = @($body | Select-String -Pattern "WARNING|ERROR" -SimpleMatch:$false)
  if ($warn.Count) {
    Write-Host ""
    Write-Host "$($warn.Count) warning/error lines. Most recent:" -ForegroundColor Yellow
    $warn | Select-Object -Last 5 | ForEach-Object { Write-Host "  $($_.Line)" }
  }
}
