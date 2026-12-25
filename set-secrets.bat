@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" tools\push_secrets.py %*
pause
