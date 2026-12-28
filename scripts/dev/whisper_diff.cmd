@echo off
rem DEV only, read-only (#90): explains a Whisper parity difference chunk by chunk (text, timestamps,
rem probability, serialization, chunk plan, retried chunks) and where words/sentences first differ.
rem   scripts\dev\whisper_diff.cmd fd8bc9bdad744be4b90b29f5220e784a parity-fd8bc9bd-20261228-1541-x1 parity-fd8bc9bd-20261228-1541-x4
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\whisper_diff.py %*
exit /b %ERRORLEVEL%
