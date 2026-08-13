@echo off
setlocal EnableExtensions
REM ===========================================================================
REM  FWres - install OPTIONAL dependencies
REM  (pillow, numpy, sounddevice, pyserial)
REM
REM  These are NOT required. FWres and all its features run on stock Python 3 +
REM  Tkinter with none of them installed - each has a stdlib/ctypes fallback.
REM  Installing them just makes some features nicer/faster.
REM
REM  Just double-click this file, or run it from a command prompt.
REM ===========================================================================

REM Pick a Python interpreter: prefer the "py" launcher, else "python" on PATH.
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo.
    echo   ERROR: No Python 3 found on PATH ^(tried "py -3" and "python"^).
    echo   Install Python 3 from https://www.python.org/ and re-run this script.
    echo.
    pause
    exit /b 1
)

echo.
echo   Using interpreter:  %PY%
%PY% --version
echo.
echo   Installing FWres optional dependencies:
echo     pillow, numpy, sounddevice, pyserial
echo.

REM Upgrade pip first (best effort; ignore failure), then install the list.
%PY% -m pip install --upgrade pip
%PY% -m pip install -r "%~dp0requirements-optional.txt"
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo   Done. All optional dependencies installed.
) else (
    echo   pip finished with errors ^(exit %RC%^).
    echo   FWres still runs without these - they are optional.
)
echo.
pause
exit /b %RC%
