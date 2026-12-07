$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectDir
$pythonCandidates = @(
    (Join-Path $projectDir '.venv\Scripts\python.exe'),
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'),
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
    (Join-Path $env:USERPROFILE 'miniconda3\python.exe')
)
$pythonCommand = Get-Command python -ErrorAction SilentlyContinue
if ($pythonCommand) { $pythonCandidates += $pythonCommand.Source }
$chosenPython = $null
foreach ($candidate in ($pythonCandidates | Select-Object -Unique)) {
    if (-not (Test-Path -LiteralPath $candidate)) { continue }
    & $candidate -c "import sys, importlib.util; spec = importlib.util.find_spec('PIL'); sys.exit(1) if sys.version_info < (3, 10) or spec is None else None; from PIL import Image; sys.exit(0 if hasattr(Image, 'Resampling') else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) { $chosenPython = $candidate; break }
}
if (-not $chosenPython) {
    Write-Host 'Python 3.10+ with Pillow is required.' -ForegroundColor Yellow
    Write-Host 'Install Pillow with: python -m pip install -r image_screener\requirements.txt'
    exit 1
}
Write-Host "Using: $chosenPython"
& $chosenPython (Join-Path $PSScriptRoot 'server.py') @args
exit $LASTEXITCODE
