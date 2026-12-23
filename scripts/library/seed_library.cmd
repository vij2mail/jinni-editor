@echo off
rem Seed the DEV library bucket (gs://jinni-editor-dev-shree-library) from the Workshop folder (M4-04).
rem   scripts\library\seed_library.cmd plan      checks + list, no uploads
rem   scripts\library\seed_library.cmd upload    checks, then create-only upload (never replaces)
rem Needs: gcloud auth application-default login
setlocal
if "%~1"=="" (echo usage: %~nx0 plan^|upload & exit /b 2)
set "WORKSHOP=C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop"
cd /d "%~dp0\..\.."
uv run python scripts\library\seed_library.py %1 --workshop "%WORKSHOP%"
exit /b %ERRORLEVEL%
