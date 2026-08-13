# ============================================================================
#  FWres - install OPTIONAL dependencies (PowerShell)
#  (pillow, numpy, sounddevice, pyserial)
#
#  These are NOT required. FWres and all its features run on stock Python 3 +
#  Tkinter with none installed - each has a stdlib/ctypes fallback. Installing
#  them just makes some features nicer/faster.
#
#  Run:  powershell -ExecutionPolicy Bypass -File .\install_optional_deps.ps1
# ============================================================================

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$req = Join-Path $scriptDir 'requirements-optional.txt'

# Pick a Python interpreter: prefer the "py" launcher, else "python".
if (Get-Command py -ErrorAction SilentlyContinue) {
    $py = 'py'; $pyArgs = @('-3')
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $py = 'python'; $pyArgs = @()
} else {
    Write-Host ''
    Write-Host '  ERROR: No Python 3 found on PATH (tried "py" and "python").' -ForegroundColor Red
    Write-Host '  Install Python 3 from https://www.python.org/ and re-run.' -ForegroundColor Red
    Write-Host ''
    exit 1
}

Write-Host ''
Write-Host "  Using interpreter:  $py $($pyArgs -join ' ')"
& $py @pyArgs --version
Write-Host ''
Write-Host '  Installing FWres optional dependencies:'
Write-Host '    pillow, numpy, sounddevice, pyserial'
Write-Host ''

& $py @pyArgs -m pip install --upgrade pip
& $py @pyArgs -m pip install -r $req
$rc = $LASTEXITCODE

Write-Host ''
if ($rc -eq 0) {
    Write-Host '  Done. All optional dependencies installed.' -ForegroundColor Green
} else {
    Write-Host "  pip finished with errors (exit $rc)." -ForegroundColor Yellow
    Write-Host '  FWres still runs without these - they are optional.'
}
Write-Host ''
exit $rc
