@echo off
rem DEV only (jinni-editor-dev): run intake / analyze / assets on one recording before M3.
rem   scripts\dev\dev_run.cmd upload-raw fd8bc9bdad744be4b90b29f5220e784a --workshop "C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop"
rem   scripts\dev\dev_run.cmd create-run fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\dev_run.cmd execute intake fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\dev_run.cmd execute analyze fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\dev_run.cmd seed-decisions fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\dev_run.cmd execute assets fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\dev_run.cmd status fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\dev_run.cmd validate-assets fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\dev_run.py %*
exit /b %ERRORLEVEL%
