@echo off
rem DEV render-quality investigation on the laptop (no cloud jobs). Writes quality-<video>-<run>\ here.
rem   scripts\dev\quality.cmd stages  fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\quality.cmd samples fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01 [--start SECONDS] [--fresh]
rem   scripts\dev\quality.cmd compare fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01   (existing samples only)
rem samples reuses every sample video that already exists; --fresh renders them again.
setlocal
if "%~3"=="" (echo usage: %~nx0 stages^|samples^|compare VIDEO RUN [--start S] & exit /b 2)
set "WS=C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop"
set "OPS=%WS%\Oprations"
set "ORIGINAL="
for %%F in ("%OPS%\Queue\%2_*.mov") do set "ORIGINAL=%%~fF"
set "APPROVED="
for %%F in ("%OPS%\Completed\%2_*_edited_v1.mp4") do set "APPROVED=%%~fF"
set "GCP="
for %%F in ("%USERPROFILE%\Downloads\Jinni-Editor-DEV\*.mp4") do set "GCP=%%~fF"
if not defined ORIGINAL (echo original not found in %OPS%\Queue & exit /b 1)
if not defined APPROVED (echo approved edit not found in %OPS%\Completed & exit /b 1)
if not defined GCP (echo GCP render not found in %USERPROFILE%\Downloads\Jinni-Editor-DEV & exit /b 1)
echo original: %ORIGINAL%
echo approved: %APPROVED%
echo gcp:      %GCP%
cd /d "%~dp0\..\.."
uv run python scripts\dev\quality.py %1 %2 %3 --original "%ORIGINAL%" --approved "%APPROVED%" --gcp "%GCP%" ^
  --face-model "%WS%\tools\beauty\models\face_landmarker.task" --presets "%WS%\tools\beauty\presets" %4 %5 %6 %7
exit /b %ERRORLEVEL%
