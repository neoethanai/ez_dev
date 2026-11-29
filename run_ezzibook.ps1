# Navigate to the project directory
Set-Location -Path "C:\Users\Dell\Downloads\misc\niftyflow\hopeless\ezzibook\dev_eb"

# Stop only stale Uvicorn / port-8000 processes (never all Python processes)
Write-Host "Stopping any stale Uvicorn process on port 8000..." -ForegroundColor Yellow
& ".\stop_ezzibook.ps1"

# Launch Uvicorn in its own console window so ISE's stdout pipeline is never trapped
Write-Host "Starting Uvicorn server..." -ForegroundColor Green
Start-Process -FilePath ".\.venv\Scripts\python.exe" -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload") -WorkingDirectory "C:\Users\Dell\Downloads\misc\niftyflow\hopeless\ezzibook\dev_eb" -WindowStyle Normal

Write-Host "EzziBook URLs:" -ForegroundColor Green
Write-Host "  http://localhost:8000" -ForegroundColor Green
Write-Host "  http://localhost:8000/owner" -ForegroundColor Green
Write-Host "  http://localhost:8000/admin" -ForegroundColor Green

