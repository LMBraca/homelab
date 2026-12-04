<#
.SYNOPSIS
  Pushes solsniper to the server, carries .env across, and rebuilds it.

.DESCRIPTION
  push-to-server.ps1 deliberately excludes *.env from the general sync, so
  secrets never ride along with a routine code push. This script copies the
  key across as its own explicit step instead - visible, intentional, and
  skippable once the server already has it.

  Run from anywhere:  ./solsniper/deploy.ps1

.EXAMPLE
  ./deploy.ps1              # push code + .env, rebuild, tail logs
  ./deploy.ps1 -NoEnv       # code only, leave the server's .env alone
  ./deploy.ps1 -NoLogs      # push and rebuild, do not tail
#>
param(
  [switch]$NoEnv,
  [switch]$NoLogs
)

$ErrorActionPreference = "Stop"

$Server    = "luis@100.87.156.88"
$RemoteDir = "/opt/homelab/solsniper"
$Here      = $PSScriptRoot
$HomelabRoot = Split-Path $Here -Parent

# --- 1. Code -----------------------------------------------------------
Write-Host "==> Pushing code..." -ForegroundColor Cyan
& (Join-Path $HomelabRoot "push-to-server.ps1") "solsniper"
if ($LASTEXITCODE -ne 0) { throw "push-to-server.ps1 failed" }

# --- 2. Secret ---------------------------------------------------------
if (-not $NoEnv) {
  $envFile = Join-Path $Here ".env"
  if (-not (Test-Path $envFile)) {
    Write-Host "!! No local .env - skipping. Create one from .env.example." -ForegroundColor Yellow
  } else {
    Write-Host "==> Copying .env (RPC key) to the server..." -ForegroundColor Cyan
    & scp $envFile "${Server}:${RemoteDir}/.env"
    if ($LASTEXITCODE -ne 0) { throw "scp of .env failed" }
    # Readable only by the owner: it is an API key, and later a wallet key.
    & ssh $Server "chmod 600 ${RemoteDir}/.env"
  }
}

# --- 3. Rebuild --------------------------------------------------------
Write-Host "==> Rebuilding container..." -ForegroundColor Cyan
& ssh $Server "cd $RemoteDir && docker compose up -d --build"
if ($LASTEXITCODE -ne 0) { throw "docker compose up failed" }

Write-Host ""
Write-Host "Deployed." -ForegroundColor Green
Write-Host ""
Write-Host "  ssh $Server"
Write-Host "  cd $RemoteDir"
Write-Host "  docker compose exec solsniper python -m sniper.cli status"
Write-Host "  docker compose exec solsniper python -m sniper.cli report"
Write-Host ""

if (-not $NoLogs) {
  Write-Host "Tailing logs (Ctrl+C to stop - the bot keeps running)..." -ForegroundColor Cyan
  & ssh $Server "cd $RemoteDir && docker compose logs -f --tail=40"
}
