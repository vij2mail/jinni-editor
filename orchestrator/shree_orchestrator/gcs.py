"""Cloud Storage for the orchestrator: read manifests, create-only writes of its own records.

The same rules as ``shree_jobs.runtime.storage.GcsStorage`` (``if_generation_match=0``, so nothing is
ever replaced), without that package's media dependencies, so callback-api's image stays small.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Stat:
    uri: str
    bytes: int
    generation: str | None = None


def _split(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError(f"not a gs:// URI: {uri}")
    bucket, _, name = uri[5:].partition("/")
    return bucket, name


class GcsStore:
    def __init__(self, client: Any = None) -> None:
        if client is None:
            from google.cloud import storage

            client = storage.Client()
        self.client = client

    def stat(self, uri: str) -> Stat | None:
        bucket, name = _split(uri)
        blob = self.client.bucket(bucket).get_blob(name)
        return (
            None
            if blob is None
            else Stat(uri, int(blob.size or 0), str(blob.generation) if blob.generation else None)
        )

    def read_bytes(self, uri: str) -> bytes:
        bucket, name = _split(uri)
        data: bytes = self.client.bucket(bucket).blob(name).download_as_bytes()
        return data

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> Stat:
        from google.api_core.exceptions import PreconditionFailed

        bucket, name = _split(uri)
        try:
            self.client.bucket(bucket).blob(name).upload_from_string(
                data, content_type=content_type or "application/octet-stream", if_generation_match=0
            )
        except PreconditionFailed as e:
            raise FileExistsError(uri) from e
        return Stat(uri, len(data))

    def copy(self, src: str, dst: str) -> Stat:
        """Server-side copy, create-only (``if_generation_match=0`` on the destination): an existing object
        is never replaced (FileExistsError). Large objects take several rewrite calls; nothing passes
        through this process. The destination gets the bucket's own access rules (no ACLs are set)."""
        from google.api_core.exceptions import PreconditionFailed

        sb, sn = _split(src)
        db, dn = _split(dst)
        source = self.client.bucket(sb).blob(sn)
        dest = self.client.bucket(db).blob(dn)
        token, total = None, 0
        try:
            while True:
                token, _, total = dest.rewrite(source, token=token, if_generation_match=0)
                if token is None:
                    break
        except PreconditionFailed as e:
            raise FileExistsError(dst) from e
        return Stat(dst, int(total or 0))

    def sha256(self, uri: str, chunk: int = 8 * 1024 * 1024) -> str:
        """SHA-256 of an object, streamed (an original is up to ~2 GB; nothing is kept in memory)."""
        import hashlib

        bucket, name = _split(uri)
        h = hashlib.sha256()
        with self.client.bucket(bucket).blob(name).open("rb", chunk_size=chunk) as fh:
            while data := fh.read(chunk):
                h.update(data)
        return h.hexdigest()

    def list(self, prefix: str) -> list[str]:
        bucket, name = _split(prefix if "/" in prefix[5:] else prefix + "/")
        return [f"gs://{bucket}/{b.name}" for b in self.client.list_blobs(bucket, prefix=name)]
