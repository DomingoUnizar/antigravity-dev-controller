@echo off
cd /d "%~dp0"
py -3 -X utf8 setup_controller.py
if errorlevel 1 pause
