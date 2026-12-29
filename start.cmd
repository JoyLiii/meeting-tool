@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" echo Not installed yet: .venv\Scripts\python.exe is not in this folder. & echo See the install section of README.md. In this folder run: uv sync & pause & exit /b 1
if not defined MEETING_TOOL_MODEL if not exist "models\breeze-asr-25-ct2\model.bin" echo Note: the speech model is not in models\breeze-asr-25-ct2 yet. The panel opens, but a live meeting cannot start. See README.md.
".venv\Scripts\python.exe" -X utf8 -m meeting_tool.server %*
if errorlevel 1 pause
