@echo off
rem DEV only (#25 part 2): final QC on an APPROVED reference edit, read-only; report in .qc-reference\
rem   scripts\dev\qc_reference.cmd gemini
rem   scripts\dev\qc_reference.cmd cancer --original "<path to the Cancer original .mov>"
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\qc_reference.py %*
exit /b %ERRORLEVEL%
