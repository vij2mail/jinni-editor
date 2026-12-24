@echo off
rem Roll a published shree-media image into the five DEV Cloud Run jobs (M2-10). DEV only.
rem Run from the repo root in cmd:   scripts\deploy\roll_dev_image.cmd <40-character git commit sha> [job ...]
rem Jobs default to all five; name some (e.g. "analyze") to leave the others - and executions that
rem are about to start on them, like a render in progress - on their current image.
rem The commit must have been published by the "dev image" workflow (immutable commit tag).
rem The jobs are pointed at the image DIGEST (repo@sha256:...), not the tag, so what runs can never
rem change underneath them. Terraform ignores the jobs' image (lifecycle ignore_changes), so this does
rem not fight Terraform: afterwards `terraform -chdir=infra/envs/dev plan` must still say "No changes".
setlocal EnableDelayedExpansion
set "PROJECT=jinni-editor-dev"
set "REGION=us-central1"
set "REPO=%REGION%-docker.pkg.dev/%PROJECT%/jinni-editor/shree-media"
set "SHA=%~1"
set "JOBS=%~2 %~3 %~4 %~5 %~6"
if "%~2"=="" set "JOBS=intake analyze assets render qc"

if "%SHA%"=="" goto :usage
if not "%SHA:~40%"=="" goto :usage
if "%SHA:~39,1%"=="" goto :usage
echo %SHA%| findstr /r /x "[0-9a-f]*" >nul || goto :usage

set "DIGEST="
for /f "usebackq delims=" %%d in (`gcloud artifacts docker images describe "%REPO%:%SHA%" --project %PROJECT% --format="value(image_summary.digest)" 2^>nul`) do set "DIGEST=%%d"
if not defined DIGEST (
  echo Image %REPO%:%SHA% not found. Run the "dev image" workflow for that commit first.
  exit /b 1
)
set "IMAGE=%REPO%@%DIGEST%"
echo Rolling %IMAGE%
echo   ^(commit %SHA%^) into: %JOBS% in %PROJECT%

for %%j in (%JOBS%) do (
  call gcloud run jobs update %%j-job --region %REGION% --project %PROJECT% --image "%IMAGE%" --quiet --format=none
  if errorlevel 1 (
    echo FAILED on %%j-job - the jobs before it already run the new image; re-run to finish.
    exit /b 1
  )
  echo   %%j-job updated
)
echo Done. Check one: gcloud run jobs describe analyze-job --region %REGION% --project %PROJECT% ^| findstr /c:"Image"
exit /b 0

:usage
echo usage: scripts\deploy\roll_dev_image.cmd ^<40-character lowercase git commit sha^>
exit /b 2
