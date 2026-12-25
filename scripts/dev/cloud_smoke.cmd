@echo off
rem DEV only: end-to-end smoke test of the cloud orchestration on a new run forked from Virgo's
rem (nothing transcribed again, no existing run or approved video touched; about $0.02).
rem   scripts\dev\cloud_smoke.cmd            (or: scripts\dev\cloud_smoke.cmd --run smoke-YYYYMMDD-HHMM to re-check)
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\cloud_smoke.py %*
exit /b %ERRORLEVEL%
