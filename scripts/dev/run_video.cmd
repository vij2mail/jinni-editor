@echo off
rem DEV only: one recording from upload to a verified HQ_1080 final, through the orchestrator workflow.
rem   scripts\dev\run_video.cmd "C:\SRC\SEEMA VIJAY\videos\Leo.mov" Leo [TASKS]
rem Re-run the same line at any time: finished steps are kept, a failed job is retried once with a new
rem attempt, nothing is overwritten. Stops at "waiting" until scripts\dev\decisions\VIDEO.json exists.
setlocal
if "%~2"=="" (echo usage: %~nx0 RECORDING Name [TASKS] & exit /b 2)
set "TASKS=%~3"
if not defined TASKS set "TASKS=8"
cd /d "%~dp0\..\.."
uv run python scripts\dev\orchestrate.py run "%~f1" %2 --tasks %TASKS%
exit /b %ERRORLEVEL%
