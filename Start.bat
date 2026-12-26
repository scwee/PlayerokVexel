@echo off
cd /d "%~dp0bot"
".venv\Scripts\python.exe" -m vexel %*
if errorlevel 1 pause
