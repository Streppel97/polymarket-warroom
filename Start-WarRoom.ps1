# Polymarket War Room Startup Script
$ProjectRoot = "C:\Users\thijs\polymarket-warroom"
$FrontendDir  = "$ProjectRoot\frontend"

Write-Host ""
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "   Polymarket War Room - Starting Up" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host ""

# Kill anything on ports 8000 and 3000 (backend + frontend)
# Port 3001 is goosed — started separately below if installed
Write-Host "Clearing ports..." -ForegroundColor Yellow
foreach ($port in @(8000, 3000)) {
    $found = netstat -ano | Select-String ":$port " | ForEach-Object {
        ($_ -split '\s+')[-1]
    } | Where-Object { $_ -match '^\d+$' } | Sort-Object -Unique
    foreach ($p in $found) {
        Stop-Process -Id ([int]$p) -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 1

# Start Goose (code improvement agent)
# Hardcoded path — update if you move the Goose installation
$GooseExe = "C:\Users\thijs\Downloads\Leona Mare\Goose-win32-x64\dist-windows\goose.exe"

# Also accept goose.exe or goosed.exe anywhere on PATH as fallback
if (-not (Test-Path $GooseExe)) {
    $fallback = Get-Command goose -ErrorAction SilentlyContinue
    if (-not $fallback) { $fallback = Get-Command goosed -ErrorAction SilentlyContinue }
    $GooseExe = if ($fallback) { $fallback.Source } else { $null }
}

if ($GooseExe -and (Test-Path $GooseExe)) {
    Write-Host "Starting Goose (code improvement agent)..." -ForegroundColor Magenta
    # Kill anything on port 3001 first
    $found3001 = netstat -ano | Select-String ":3001 " | ForEach-Object {
        ($_ -split '\s+')[-1]
    } | Where-Object { $_ -match '^\d+$' } | Sort-Object -Unique
    foreach ($p in $found3001) {
        Stop-Process -Id ([int]$p) -Force -ErrorAction SilentlyContinue
    }
    Start-Process powershell -ArgumentList "-NoExit", "-Command", `
        "`$Host.UI.RawUI.WindowTitle = 'Goose - War Room'; & '$GooseExe' session --headless --port 3001"
    Write-Host "Goose started on port 3001." -ForegroundColor Magenta
    $goosedPath = $GooseExe
} else {
    Write-Host "Goose not found at configured path (optional — set GOOSE_ENABLED=false in .env to suppress)" -ForegroundColor DarkGray
    $goosedPath = $null
}

# Start Backend
Write-Host "Starting backend..." -ForegroundColor Green
Start-Process powershell -ArgumentList "-NoExit", "-Command", `
    "`$Host.UI.RawUI.WindowTitle = 'Backend - War Room'; cd '$ProjectRoot'; uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload"

# Wait until backend responds
Write-Host "Waiting for backend..." -ForegroundColor Yellow
for ($i = 1; $i -le 30; $i++) {
    Start-Sleep -Seconds 1
    try {
        Invoke-WebRequest -Uri "http://localhost:8000/docs" -TimeoutSec 1 -ErrorAction Stop | Out-Null
        Write-Host "Backend ready." -ForegroundColor Green
        break
    } catch {}
    Write-Host "  $i/30..." -ForegroundColor DarkGray
}

# Start Frontend
Write-Host "Starting frontend..." -ForegroundColor Green
Start-Process powershell -ArgumentList "-NoExit", "-Command", `
    "`$Host.UI.RawUI.WindowTitle = 'Frontend - War Room'; cd '$FrontendDir'; npm run dev"

Write-Host ""
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  Backend:   http://localhost:8000" -ForegroundColor Green
Write-Host "  Dashboard: http://localhost:3000" -ForegroundColor Green
Write-Host "  API docs:  http://localhost:8000/docs" -ForegroundColor Green
if ($goosedPath) {
Write-Host "  Goose:     http://localhost:3001" -ForegroundColor Magenta
}
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host ""
