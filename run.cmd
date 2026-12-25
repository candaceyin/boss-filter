@echo off
set PYTHONIOENCODING=utf-8
rem One-click runner (batch): loads .env then runs boss-filter.
rem Usage:  run.cmd --max-jobs 30
rem         run.cmd --score-only
setlocal enabledelayedexpansion
cd /d "%~dp0"

if not exist ".env" (
  echo [!] .env not found. Create it first ^(see .env.example^).
  exit /b 1
)

for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
  if not "%%a"=="" set "%%a=%%b"
)

rem Validate key is ASCII (no masked bullets).
echo %LLM_API_KEY%| findstr /r "[^ -~]" >nul
if not errorlevel 1 (
  echo [!] LLM_API_KEY in .env contains non-ASCII chars. Put the real key in .env.
  exit /b 1
)

python -m src.main %*
endlocal
