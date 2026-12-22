@echo off
rem Upload the pinned Whisper medium model to a project's library bucket (M2-08), once per project.
rem Run from the repo root in cmd:   scripts\models\publish_whisper.cmd [dev^|prd]   (default dev)
rem Needs: Python 3 and gcloud on PATH, logged in (gcloud auth login) as a project owner.
rem Downloads the files from Hugging Face at the pinned revision, checks every SHA-256, then copies
rem them with if-generation-match=0 (never overwrites; files already there are compared by MD5).
setlocal
set "ENV=%~1"
if "%ENV%"=="" set "ENV=dev"
set "BUCKET=jinni-editor-%ENV%-shree-library"

python jobs\fetch_models.py publish whisper-medium --bucket %BUCKET% || goto :fail
call gcloud storage ls --long gs://%BUCKET%/models/whisper/faster-whisper-medium/ --recursive
echo Whisper medium is in gs://%BUCKET%/models/
exit /b 0

:fail
echo FAILED - see above.
exit /b 1
