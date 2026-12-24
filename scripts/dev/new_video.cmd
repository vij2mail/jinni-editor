@echo off
rem DEV only: a new recording from upload to analysis, then its analysis files for writing decisions.
rem   scripts\dev\new_video.cmd "C:\SRC\SEEMA VIJAY\videos\Taurus.mp4" taurus
rem The recording is never changed: it is hard-linked (or copied) into the intake folder's Queue.
rem Prints VIDEO and RUN; ends with the analysis files under ...\Jinni-Editor-DEV-Intake\Review\VIDEO\RUN.
setlocal
if "%~2"=="" (echo usage: %~nx0 RECORDING name & exit /b 2)
set "REC=%~f1"
set "NAME=%~2"
if not defined INTAKE_DIR set "INTAKE_DIR=C:\SRC\SEEMA VIJAY\Jinni-Editor-DEV-Intake"
cd /d "%~dp0\..\.."
set "T0=%TIME%"
echo [%TIME%] %NAME%: prepare (SHA-256, ffprobe, manifest)
set "VID="
for /f "usebackq delims=" %%i in (`uv run python scripts\dev\dev_run.py prepare-raw "%REC%" --workshop "%INTAKE_DIR%"`) do set "VID=%%i"
if not defined VID goto fail
echo %VID%| findstr /r /x "[0-9a-f]*" >nul || goto fail
set "RUN=dev-%NAME%-%VID:~0,8%"
echo VIDEO=%VID%  RUN=%RUN%
echo %VID% %RUN%> "%INTAKE_DIR%\%NAME%.run.txt"
echo [%TIME%] %NAME%: upload original + manifest (manifest last)
uv run python scripts\dev\dev_run.py upload-raw %VID% --workshop "%INTAKE_DIR%" || goto fail
uv run python scripts\dev\dev_run.py create-run %VID% %RUN% || goto fail
echo [%TIME%] %NAME%: intake
uv run python scripts\dev\dev_run.py execute intake %VID% %RUN% || goto fail
echo [%TIME%] %NAME%: analysis
uv run python scripts\dev\dev_run.py execute analyze %VID% %RUN% || goto fail
uv run python scripts\dev\dev_run.py download-analysis %VID% %RUN% --to "%INTAKE_DIR%\Review" || goto fail
echo [%TIME%] %NAME%: intake + analysis done (started %T0%). VIDEO=%VID% RUN=%RUN%
exit /b 0
:fail
echo [%TIME%] %NAME%: FAILED - see above. Nothing is lost: re-run this script, finished steps are kept.
exit /b 1
