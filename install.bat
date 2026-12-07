@echo off
rem Runs install.ps1 without changing the PowerShell execution policy for the system.
rem   install.bat              install or update
rem   install.bat -Uninstall   remove the plug-ins and the GEGL modules
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set RC=%ERRORLEVEL%
echo.
pause
exit /b %RC%
