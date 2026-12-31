@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" echo Not installed yet: .venv\Scripts\python.exe is not in this folder. & echo Do step 1 of README.md first. In this folder run: uv sync --only-group desk --python 3.12 & pause & exit /b 1
".venv\Scripts\python.exe" -m meeting_tool.desk %*
if errorlevel 1 pause
