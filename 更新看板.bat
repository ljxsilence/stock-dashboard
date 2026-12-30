@echo off
cd /d %~dp0
echo Updating stock dashboard...
python update.py
echo.
pause
