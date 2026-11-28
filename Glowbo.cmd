@echo off
rem Glowbo launcher: sets up .venv on first run, then starts Glowbo.
rem With the tray app built (tray\build.cmd -> Glowbo.exe) it starts the tray, which runs
rem and watches the engine; otherwise the engine alone, in the background.
rem Logs: %APPDATA%\Glowbo\glowbo.log
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Setting up Glowbo, first run only...
  py -3.13 -m venv .venv 2>nul || python -m venv .venv
  if not exist ".venv\Scripts\python.exe" (
    echo Could not create a Python environment. Install Python 3.12 or newer from python.org.
    pause
    exit /b 1
  )
)
fc /b requirements.txt .venv\requirements.stamp >nul 2>&1
if errorlevel 1 (
  echo Installing requirements...
  ".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    pause
    exit /b 1
  )
  copy /y requirements.txt .venv\requirements.stamp >nul
)
if exist "Glowbo.exe" (
  start "" "Glowbo.exe" %*
) else (
  start "" ".venv\Scripts\pythonw.exe" -m glowbo %*
)
