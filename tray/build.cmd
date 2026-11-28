@echo off
rem Build the tray app and drop it at the repo root as Glowbo.exe.
rem If Glowbo is running, quit it first (tray menu > Quit Glowbo): Windows locks a running exe.
cd /d "%~dp0"
cargo build --release || exit /b 1
copy /y "target\release\glowbo-tray.exe" "..\Glowbo.exe" >nul || (
  echo Could not replace Glowbo.exe. Is it still running?
  exit /b 1
)
echo Built ..\Glowbo.exe
