# Polymarket War Room Startup Script
Write-Host "Starting Polymarket War Room..." -ForegroundColor Cyan

# Start backend in a new window — activate venv first
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd C:\Users\thijs\polymarket-warroom; .\.venv\Scripts\Activate.ps1; uvicorn backend.main:app --reload"

# Wait for backend to be ready
Write-Host "Waiting for backend..." -ForegroundColor Yellow
Start-Sleep -Seconds 5

# Start frontend in a new window
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd C:\Users\thijs\polymarket-warroom\frontend; npm run dev"

Write-Host ""
Write-Host "Backend:   http://localhost:8000" -ForegroundColor Green
Write-Host "Dashboard: http://localhost:3000" -ForegroundColor Green
Write-Host "API docs:  http://localhost:8000/docs" -ForegroundColor Green