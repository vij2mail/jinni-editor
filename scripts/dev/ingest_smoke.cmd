@echo off
rem DEV only: validate the upload trigger (raw-uploads -> intake-api) with NEW video ids only: valid upload,
rem duplicate event, same file under another id, bad SHA-256, non-manifest object, other videos untouched,
rem intake + analysis succeeding and the run waiting for reviewed decisions. A ~1 min complete fixture; cents.
rem   scripts\dev\ingest_smoke.cmd [--source "C:\SRC\SEEMA VIJAY\videos\Virgo.mov"] [--reading-s 20 --tail-s 20]
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\ingest_smoke.py %*
exit /b %ERRORLEVEL%
