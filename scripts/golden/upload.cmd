@echo off
rem Build the golden-video package (M1-11) on Vijay's laptop and upload it to the dev golden bucket.
rem Run from the repo root (C:\SRC\SEEMA VIJAY\jinni-editor) in cmd:   scripts\golden\upload.cmd
rem Needs: uv, ffmpeg on PATH, gcloud logged in as a project owner (gcloud auth login).
rem Inputs: the Workshop Proxies folders (proxy.mp4, assets_v3, assets_pro, subtitles_v3.srt),
rem         Workshop\tools\beauty, and Workshop\Oprations\Golden\analysis\<videoId>\ (asr.json,
rem         whisper.json, plain.wav, normalised.wav - delivered by Claude).
rem The package is copied (originals untouched) to Workshop\Oprations\Golden\package_v1.
setlocal
set "WORKSHOP=C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop"
set "OUT=%WORKSHOP%\Oprations\Golden\package_v1"
set "BUCKET=gs://jinni-editor-dev-shree-golden/v1"

uv run python -m shree_evals.golden build --proxies "%WORKSHOP%\Oprations\Proxies" --beauty "%WORKSHOP%\tools\beauty" --analysis "%WORKSHOP%\Oprations\Golden\analysis" --out "%OUT%" || goto :fail
uv run python -m shree_evals.golden check --root "%OUT%" --variant full || goto :fail
call gcloud storage rsync --recursive "%OUT%" %BUCKET% || goto :fail
call gcloud storage ls --long --recursive %BUCKET% | find /c "gs://"
echo Golden package uploaded to %BUCKET%
exit /b 0

:fail
echo FAILED - nothing more was uploaded.
exit /b 1
