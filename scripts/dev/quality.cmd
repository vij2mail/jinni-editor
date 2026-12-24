@echo off
rem DEV render-quality investigation on the laptop (no cloud jobs). Writes quality-<video>-<run>\ here.
rem   scripts\dev\quality.cmd stages  fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01
rem   scripts\dev\quality.cmd samples fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01 [--start SECONDS] [--fresh]
rem   scripts\dev\quality.cmd compare fd8bc9bdad744be4b90b29f5220e784a dev-gemini-01   (existing samples only)
rem samples reuses every sample video that already exists; --fresh renders them again.
rem A fresh recording (not in Oprations\Queue, no approved edit, no GCP render yet): set ORIGINAL first, e.g.
rem   set "ORIGINAL=C:\SRC\SEEMA VIJAY\videos\Leo.mov"
rem   scripts\dev\quality.cmd samples 7836eb1bcdda48f0b6f21f6586be4b3d dev-leo-7836eb1b --variants hq1080
setlocal
if "%~3"=="" (echo usage: %~nx0 stages^|samples^|compare VIDEO RUN [options] & exit /b 2)
set "WS=C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop"
set "OPS=%WS%\Oprations"
if not defined ORIGINAL for %%F in ("%OPS%\Queue\%2_*.mov") do set "ORIGINAL=%%~fF"
if not defined APPROVED for %%F in ("%OPS%\Completed\%2_*_edited_v1.mp4") do set "APPROVED=%%~fF"
if not defined GCP for %%F in ("%USERPROFILE%\Downloads\Jinni-Editor-DEV\%2*.mp4") do set "GCP=%%~fF"
if not defined ORIGINAL (echo original not found in %OPS%\Queue: set ORIGINAL=path-to-the-recording & exit /b 1)
set "ARGS=--original "%ORIGINAL%""
if defined APPROVED (set ARGS=%ARGS% --approved "%APPROVED%") else (echo approved: none ^(fresh recording^))
if defined GCP (set ARGS=%ARGS% --gcp "%GCP%") else (echo gcp render: none)
echo original: %ORIGINAL%
if defined APPROVED echo approved: %APPROVED%
if defined GCP echo gcp:      %GCP%
cd /d "%~dp0\..\.."
uv run python scripts\dev\quality.py %1 %2 %3 %ARGS% ^
  --face-model "%WS%\tools\beauty\models\face_landmarker.task" --presets "%WS%\tools\beauty\presets" %4 %5 %6 %7
exit /b %ERRORLEVEL%
