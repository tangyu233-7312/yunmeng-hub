@echo off
setlocal
chcp 65001 >nul
if not exist "%~dp0.venv\Scripts\python.exe" (
  echo 请先按 README 建立源码目录下的 .venv 环境。
  pause
  exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -B -X utf8 "%~dp0scripts\story_backup.py"
set "RESULT=%ERRORLEVEL%"
pause
exit /b %RESULT%
