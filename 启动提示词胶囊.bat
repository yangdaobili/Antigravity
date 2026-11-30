@echo off
setlocal
cd /d "%~dp0" || exit /b 1
where.exe pythonw.exe >nul 2>&1
if not errorlevel 1 (
    start "" pythonw.exe -X utf8 -m prompt_capsule.app
    exit /b
)
set "CAPSULE_PYTHONW=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\pythonw.exe"
if exist "%CAPSULE_PYTHONW%" (
    start "" "%CAPSULE_PYTHONW%" -X utf8 -m prompt_capsule.app
    exit /b
)
echo Python 3.12 with Tk was not found. Install it and add pythonw.exe to PATH.
pause
exit /b 1
