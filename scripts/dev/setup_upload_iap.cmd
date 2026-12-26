@echo off
rem DEV only, once, BEFORE the Terraform apply that creates upload-api (M4-06 phone upload).
rem   scripts\dev\setup_upload_iap.cmd
rem 1. Shows whether jinni-editor-dev belongs to a Google Cloud organization (decides step 3).
rem 2. Creates the IAP service agent (Terraform grants it run.invoker on upload-api; the agent must exist).
rem 3. Prints the OAuth client steps needed when the project has no organization (personal Google accounts).
rem Changes nothing else. No secrets are printed or stored in the repo.
setlocal
set "PROJECT=jinni-editor-dev"

echo === 1. organization ===
call gcloud projects describe %PROJECT% --format="value(parent.type,parent.id)" || exit /b 1
echo (empty or "folder"/"organization" above; empty = no organization)

echo.
echo === 2. IAP service agent ===
call gcloud beta services identity create --service=iap.googleapis.com --project=%PROJECT% || exit /b 1

echo.
echo === 3. only if step 1 showed NO organization ===
echo IAP then needs your own OAuth client (Google-managed clients only admit users of an organization):
echo   a. Console ^> Google Auth Platform ^> Branding: app name "Jinni upload (DEV)", support e-mail = yours.
echo      Audience: External; add the uploader accounts as test users (or publish the app).
echo   b. Clients ^> Create client ^> Web application. Authorized redirect URI:
echo        https://iap.googleapis.com/v1/oauth/clientIds/CLIENT_ID:handleRedirect
echo      (CLIENT_ID = the new client's id). Keep the secret out of the repo.
echo   c. Save OUTSIDE the repo as iap_settings.yaml:
echo        access_settings:
echo          oauth_settings:
echo            client_id: CLIENT_ID
echo            client_secret: CLIENT_SECRET
echo      then run:  gcloud iap settings set iap_settings.yaml --project=%PROJECT%
echo      and delete the file.
echo.
echo Then: set upload_image and uploaders in infra\envs\dev\terraform.tfvars, plan, review, apply.
