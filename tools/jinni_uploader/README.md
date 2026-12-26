# jinni-uploader

Uploads raw recordings from the laptop to `shree-raw`; the cloud flow starts by itself (M4-03).

    scripts\dev\upload.cmd "C:\SRC\SEEMA VIJAY\videos\Scorpio.mov" "C:\SRC\SEEMA VIJAY\videos\Libra.mov"

Per file, independently (one failure never stops the others; exit code 1 if any failed):

1. SHA-256 + MD5 in one pass; stream info (ffprobe). HDR or unreadable files stop here.
2. Video id = first 32 hex of the SHA-256: the same file always gets the same id, so uploading it again
   changes nothing (`already_uploaded`).
3. Resumable upload of the original to `<id>/<name>`, create-only, 8 MiB chunks, per-file progress.
   Network errors, 429 and 5xx are retried with backoff that grows with consecutive failures (1 s to
   60 s). The session is remembered in `~/.jinni-uploader/sessions`: run the same command again after an
   interruption, even a killed process, and it continues from the last byte Cloud Storage confirmed.
   Nothing is sent twice.
4. The object's size and MD5 must equal the local file's. An object already there is reused only if it
   holds exactly these bytes; otherwise the file fails and nothing is replaced.
5. The manifest is written **last**, create-only. Its finalize event starts processing: intake-api checks
   size + SHA-256 again and starts exactly one run, which waits for reviewed editing decisions.

DEV only (the project is fixed). Needs `gcloud auth application-default login`. A proxy is not uploaded:
intake-job makes one.
