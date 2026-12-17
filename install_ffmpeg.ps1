# Installs FFmpeg (with AMD AMF, NVIDIA NVENC, Intel QSV, and ddagrab support) via WinGet.
$ErrorActionPreference = "Stop"
Write-Host "Checking for FFmpeg..." -ForegroundColor Cyan
if (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Write-Host "FFmpeg is already installed on PATH:" -ForegroundColor Green
    ffmpeg -version | Select-Object -First 1
    exit 0
}

Write-Host "Installing Gyan.FFmpeg via WinGet..." -ForegroundColor Yellow
winget install --id Gyan.FFmpeg -e --accept-package-agreements --accept-source-agreements
if ($LASTEXITCODE -eq -1978335189 -or $LASTEXITCODE -eq -1978335135) {
    Write-Host "Gyan.FFmpeg is already installed via WinGet. Restart ClipDeck or open a new terminal to refresh PATH." -ForegroundColor Green
    exit 0
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "FFmpeg installation failed (exit code $LASTEXITCODE). Please check the WinGet output above and try again." -ForegroundColor Red
    exit $LASTEXITCODE
}
Write-Host "Done. Restart ClipDeck (or open a new terminal) so Windows picks up the updated PATH." -ForegroundColor Green
