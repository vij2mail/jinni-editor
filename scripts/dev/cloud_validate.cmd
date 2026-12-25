@echo off
rem DEV only: end-to-end validation of the cloud flow with automatic checks (preflight, HQ_1080 render,
rem final QC) on a NEW run forked from Virgo's; budget-capped (default $4); ends at awaiting approval.
rem   scripts\dev\cloud_validate.cmd [--max-cost 4]
rem   scripts\dev\cloud_validate.cmd --run validate-YYYYMMDD-HHMM --check-only
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\cloud_validate.py %*
exit /b %ERRORLEVEL%
