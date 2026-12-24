@echo off
rem DEV only: decisions -> assets -> rule checks -> cut check -> parallel render -> download -> QC -> cost.
rem   scripts\dev\finish_video.cmd VIDEO RUN Leo "C:\SRC\SEEMA VIJAY\videos\Leo.mov" [TASKS]
rem The decisions file is scripts\dev\decisions\VIDEO.json. Stops at the first FAIL; nothing is overwritten.
rem The verified final is saved as NAME-2027-HQ1080.mp4 in %OUT_DIR% (default C:\SRC\SEEMA VIJAY\videos\HQ1080).
setlocal
if "%~4"=="" (echo usage: %~nx0 VIDEO RUN Name ORIGINAL [TASKS] & exit /b 2)
set "VID=%~1"
set "RUN=%~2"
set "NAME=%~3"
set "ORIG=%~f4"
set "TASKS=%~5"
if not defined TASKS set "TASKS=8"
if not defined OUT_DIR set "OUT_DIR=C:\SRC\SEEMA VIJAY\videos\HQ1080"
set "FINAL=%OUT_DIR%\%NAME%-2027-HQ1080.mp4"
cd /d "%~dp0\..\.."
set "T0=%TIME%"
echo [%TIME%] %NAME%: decisions
uv run python scripts\dev\dev_run.py seed-decisions %VID% %RUN% || goto fail
echo [%TIME%] %NAME%: assets
uv run python scripts\dev\dev_run.py execute assets %VID% %RUN% || goto fail
echo [%TIME%] %NAME%: editing-rule checks
uv run python scripts\dev\dev_run.py validate-fresh %VID% %RUN% || goto fail
echo [%TIME%] %NAME%: cut check on the original's audio
uv run python scripts\dev\dev_run.py verify-cut %VID% %RUN% || goto fail
echo [%TIME%] %NAME%: render (HQ_1080, %TASKS% parallel tasks)
uv run python scripts\dev\dev_run.py render %VID% %RUN% --tasks %TASKS% || goto fail
echo [%TIME%] %NAME%: download
if not exist "%FINAL%" uv run python scripts\dev\dev_run.py download-final %VID% %RUN% --as "%NAME%-2027-HQ1080.mp4" --to "%OUT_DIR%" || goto fail
echo [%TIME%] %NAME%: visual QC against the original
uv run python scripts\dev\dev_run.py qc %VID% %RUN% --original "%ORIG%" --final "%FINAL%" || goto fail
uv run python scripts\dev\dev_run.py report %VID% %RUN%
echo [%TIME%] %NAME%: DONE (started %T0%): %FINAL%
exit /b 0
:fail
echo [%TIME%] %NAME%: STOPPED - see above. Re-run after the fix; finished steps are kept.
exit /b 1
