@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
"C:\Python313\python.exe" daily_coach.py >> coach_log.txt 2>&1
