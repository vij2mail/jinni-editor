@echo off
rem DEV only (#90): Whisper on 1 task vs N tasks on NEW runs that reuse a finished intake; compares the
rem analysis files byte for byte and reports wall time, task-seconds and cost. Nothing approved is touched;
rem both new runs are retired at the end. Needs analyze-job on an image with #90.
rem   scripts\dev\whisper_parity.cmd fd8bc9bdad744be4b90b29f5220e784a          (Gemini, newest intake)
rem   scripts\dev\whisper_parity.cmd 806f84b81b9a403ba2d08a430cd56f2c --tasks 4 (Cancer)
rem   scripts\dev\whisper_parity.cmd VIDEO --check-only --single RUN --parallel RUN
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\whisper_parity.py %*
exit /b %ERRORLEVEL%
