"""Cloud wiring: probe an object in Cloud Storage, hand a manifest to intake-api."""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from urllib.parse import quote

from jinni_uploader.upload import to_stream_info
from shree_contracts.manifest import StreamInfo
from shree_media.probe import ENTRIES, parse_probe

log = logging.getLogger("upload_api")


def probe_gcs(uri: str) -> StreamInfo:
    """ffprobe the stored original over HTTPS (range reads; nothing is downloaded whole). The access token
    goes in a header and never into an error message or log. ValueError = not a usable recording."""
    import google.auth
    import google.auth.transport.requests

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
    creds.refresh(google.auth.transport.requests.Request())  # type: ignore[no-untyped-call]
    bucket, name = uri.removeprefix("gs://").split("/", 1)
    url = f"https://storage.googleapis.com/{bucket}/{quote(name)}"
    r = subprocess.run(  # noqa: S603 - fixed program from the image, no shell
        ["ffprobe", "-v", "error", "-headers", f"Authorization: Bearer {creds.token}\r\n",  # noqa: S607 - ffprobe from the image's PATH
         "-show_entries", ENTRIES, "-of", "json", url],
        capture_output=True, timeout=300, check=False,
    )  # fmt: skip
    if r.returncode != 0:
        raise ValueError(
            f"{name.rsplit('/', 1)[-1]} could not be read as a video (ffprobe exit {r.returncode})"
        )
    try:
        info = parse_probe(json.loads(r.stdout))
    except Exception as e:
        raise ValueError(f"{name.rsplit('/', 1)[-1]} has no usable video stream ({e})") from e
    return to_stream_info(info, name.rsplit("/", 1)[-1])


def intake_kick(intake_url: str) -> Callable[[str, str], None]:
    def kick(bucket: str, name: str) -> None:
        import google.auth.transport.requests
        import google.oauth2.id_token
        import requests

        token = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), intake_url)
        r = requests.post(f"{intake_url}/manifests", json={"bucket": bucket, "name": name},
                          headers={"Authorization": f"Bearer {token}"}, timeout=1800)  # fmt: skip
        r.raise_for_status()
        log.info("intake-api handled gs://%s/%s: %s", bucket, name, r.json().get("status"))

    return kick
