@echo off
rem DEV only: roll a callback-api image (built and pushed by the "dev image" workflow on merge) into the
rem callback-api service. Run from the repo root in cmd:  scripts\deploy\roll_dev_callback.cmd <commit sha>
rem The service is pointed at the image DIGEST (repo@sha256:...), so what runs can never change under it.
rem Terraform created the service and ignores later image changes: `terraform plan` stays "No changes".
setlocal
set "PROJECT=jinni-editor-dev"
set "REGION=us-central1"
set "REPO=%REGION%-docker.pkg.dev/%PROJECT%/jinni-editor/callback-api"
set "SHA=%~1"
if "%SHA%"=="" (echo usage: %~nx0 ^<40-character commit sha^> & exit /b 2)
if not "%SHA:~40%"=="" (echo usage: %~nx0 ^<40-character commit sha^> & exit /b 2)
if "%SHA:~39,1%"=="" (echo usage: %~nx0 ^<40-character commit sha^> & exit /b 2)
set "DIGEST="
for /f "usebackq delims=" %%d in (`gcloud artifacts docker images describe "%REPO%:%SHA%" --project %PROJECT% --format="value(image_summary.digest)"`) do set "DIGEST=%%d"
if not defined DIGEST (echo image not found: %REPO%:%SHA% & exit /b 1)
call gcloud run services update callback-api --project %PROJECT% --region %REGION% --image "%REPO%@%DIGEST%" --quiet || exit /b 1
echo callback-api now runs %REPO%@%DIGEST% (commit %SHA%)
