@echo off
cd /d "%~dp0"
pythonw internet_usage.py
if errorlevel 1 python internet_usage.py
