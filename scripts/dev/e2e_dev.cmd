@echo off
rem DEV only: END-TO-END test of the whole chain on jinni-editor-dev (docs\e2e-dev.md: prerequisites first).
rem Upload a NEW short recording -> intake -> cloud run -> stops at awaiting approval (budget-capped, default $5)
rem -> a person approves in review-ui -> --after-approval verifies the delivery in shree-output.
rem   scripts\dev\e2e_dev.cmd --source "C:\SRC\SEEMA VIJAY\videos\Virgo.mov" --no-edit-decisions [--max-usd 5]
rem   scripts\dev\e2e_dev.cmd --video VIDEO --run RUN --check-only
rem   scripts\dev\e2e_dev.cmd --video VIDEO --run RUN --after-approval --signed-url "<Download URL>"
rem Shadow LLM nodes are PAID and off unless: --shadow-nodes retakes,chapters --llm-max-usd 0.50
setlocal
cd /d "%~dp0\..\.."
uv run python scripts\dev\e2e_dev.py %*
exit /b %ERRORLEVEL%
