@echo off
rem DEV only: validate the upload trigger (raw-uploads -> intake-api) with NEW video ids only: valid upload,
rem duplicate event, same file under another id, bad SHA-256, non-manifest object, other videos untouched,
rem and the new run waiting for reviewed decisions. About a minute of recording; cents.
rem   scripts\dev\ingest_smoke.cmd [--source "C:\SRC\SEEMA VIJAY\videos\Virgo.mov"] [--seconds 60]
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\ingest_smoke.py %*
exit /b %ERRORLEVEL%
