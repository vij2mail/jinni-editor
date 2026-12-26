@echo off
rem DEV only: upload raw recordings to shree-raw (resumable, create-only, verified, manifest last).
rem Processing starts in the cloud by itself; each new run then waits for reviewed editing decisions.
rem   scripts\dev\upload.cmd "C:\SRC\SEEMA VIJAY\videos\Scorpio.mov" "C:\SRC\SEEMA VIJAY\videos\Libra.mov"
rem Interrupted? Run the same line again: each file continues where Cloud Storage stopped.
setlocal
cd /d "%~dp0\..\.."
uv run python -m jinni_uploader %*
exit /b %ERRORLEVEL%
