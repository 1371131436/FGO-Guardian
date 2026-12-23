@echo off
cd /d "%~dp0"
python v2.py ui %*
if errorlevel 1 pause
