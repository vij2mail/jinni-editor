"""Cloud Storage access for jobs: create-only writes, SHA-256 on every object, verified reads.

Every write uses ``if_generation_match=0``: it succeeds only if the object does not exist yet, so a
job can never replace an original, an approved output or another attempt's file. The SHA-256 of
each upload is stored in the object's metadata (``sha256``) and re-checked on download.

``LocalStorage`` keeps the same rules on a folder (``gs://bucket/name`` -> ``<root>/bucket/name``),
for tests and laptop runs.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    import google.cloud.storage as gcs

CHUNK = 8 * 1024 * 1024
SHA256_KEY = "sha256"


class AlreadyExistsError(FileExistsError):
    """The object exists; create-only writes never replace it."""


class IntegrityError(RuntimeError):
    """An object's bytes do not match the SHA-256 we expected (a retry would read the same bytes)."""

    permanent = True


@dataclass(frozen=True)
class ObjectInfo:
    uri: str
    bytes: int
    sha256: str | None  # None only for objects not written through this module


def split_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError(f"not a gs:// URI: {uri}")
    bucket, _, name = uri[5:].partition("/")
    if not bucket or not name or name.endswith("/"):
        raise ValueError(f"gs:// URI needs a bucket and an object name: {uri}")
    return bucket, name


def join(prefix: str, *parts: str) -> str:
    return "/".join([prefix.rstrip("/"), *(p.strip("/") for p in parts)])


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Storage(Protocol):
    def stat(self, uri: str) -> ObjectInfo | None: ...

    def upload_file(self, local: Path, uri: str, content_type: str | None = None) -> ObjectInfo:
        """Create ``uri`` from ``local``; raise AlreadyExistsError if it exists."""
        ...

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> ObjectInfo:
        """Create ``uri`` with ``data``; raise AlreadyExistsError if it exists."""
        ...

    def read_bytes(self, uri: str) -> bytes: ...

    def list(self, prefix: str) -> list[str]:
        """URIs of the objects whose names start with ``prefix`` (``gs://bucket/some/folder/``)."""
        ...

    def download_file(self, uri: str, local: Path) -> None: ...


def download_verified(storage: Storage, uri: str, local: Path, sha256: str) -> Path:
    """Download ``uri`` to ``local`` and check its SHA-256; a mismatch deletes the copy and raises."""
    local.parent.mkdir(parents=True, exist_ok=True)
    storage.download_file(uri, local)
    got = sha256_file(local)
    if got != sha256:
        local.unlink(missing_ok=True)
        raise IntegrityError(f"{uri}: SHA-256 {got} != expected {sha256}")
    return local


def read_verified(storage: Storage, uri: str, sha256: str) -> bytes:
    data = storage.read_bytes(uri)
    got = sha256_bytes(data)
    if got != sha256:
        raise IntegrityError(f"{uri}: SHA-256 {got} != expected {sha256}")
    return data


class GcsStorage:
    """google-cloud-storage, create-only. Uploads are checked with CRC32C by the client library."""

    def __init__(self, client: gcs.Client | None = None) -> None:
        if client is None:
            import google.cloud.storage as gcs

            client = gcs.Client()
        self._client = client

    def _blob(self, uri: str) -> gcs.Blob:
        bucket, name = split_uri(uri)
        return self._client.bucket(bucket).blob(name)

    def stat(self, uri: str) -> ObjectInfo | None:
        bucket, name = split_uri(uri)
        blob = self._client.bucket(bucket).get_blob(name)
        if blob is None:
            return None
        return ObjectInfo(uri, int(blob.size or 0), (blob.metadata or {}).get(SHA256_KEY))

    def upload_file(self, local: Path, uri: str, content_type: str | None = None) -> ObjectInfo:
        from google.api_core.exceptions import PreconditionFailed

        digest = sha256_file(local)
        blob = self._blob(uri)
        blob.metadata = {SHA256_KEY: digest}
        try:
            blob.upload_from_filename(
                str(local), content_type=content_type, if_generation_match=0, checksum="crc32c"
            )
        except PreconditionFailed as e:
            raise AlreadyExistsError(uri) from e
        return ObjectInfo(uri, local.stat().st_size, digest)

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> ObjectInfo:
        from google.api_core.exceptions import PreconditionFailed

        digest = sha256_bytes(data)
        blob = self._blob(uri)
        blob.metadata = {SHA256_KEY: digest}
        try:
            blob.upload_from_string(data, content_type=content_type, if_generation_match=0, checksum="crc32c")
        except PreconditionFailed as e:
            raise AlreadyExistsError(uri) from e
        return ObjectInfo(uri, len(data), digest)

    def read_bytes(self, uri: str) -> bytes:
        return bytes(self._blob(uri).download_as_bytes(checksum="crc32c"))

    def list(self, prefix: str) -> list[str]:
        bucket, _, name = prefix[5:].partition("/")
        return sorted(f"gs://{bucket}/{b.name}" for b in self._client.list_blobs(bucket, prefix=name))

    def download_file(self, uri: str, local: Path) -> None:
        self._blob(uri).download_to_filename(str(local), checksum="crc32c")


class LocalStorage:
    """Folder-backed Storage with the same create-only rule (atomic: temp file + hard link)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, uri: str) -> Path:
        bucket, name = split_uri(uri)
        # realpath + prefix check (a form static analysers recognise): the object stays under the root
        root = os.path.realpath(self.root)
        p = os.path.realpath(os.path.join(root, bucket, name))
        if not p.startswith(root + os.sep):
            raise ValueError(f"object name escapes the root: {uri}")
        return Path(p)

    def stat(self, uri: str) -> ObjectInfo | None:
        p = self.path(uri)
        if not p.is_file():
            return None
        return ObjectInfo(uri, p.stat().st_size, sha256_file(p))

    def _create(self, uri: str, fill: object) -> Path:
        dest = self.path(uri)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                if isinstance(fill, bytes):
                    f.write(fill)
                else:
                    with Path(str(fill)).open("rb") as src:
                        shutil.copyfileobj(src, f, CHUNK)
            try:
                os.link(tmp, dest)
            except FileExistsError as e:
                raise AlreadyExistsError(uri) from e
        finally:
            Path(tmp).unlink(missing_ok=True)
        return dest

    def upload_file(self, local: Path, uri: str, content_type: str | None = None) -> ObjectInfo:
        dest = self._create(uri, local)
        return ObjectInfo(uri, dest.stat().st_size, sha256_file(dest))

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> ObjectInfo:
        self._create(uri, data)
        return ObjectInfo(uri, len(data), sha256_bytes(data))

    def read_bytes(self, uri: str) -> bytes:
        return self.path(uri).read_bytes()

    def list(self, prefix: str) -> list[str]:
        bucket, _, name = prefix[5:].partition("/")
        root = self.root / bucket
        if not root.is_dir():
            return []
        names = (p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        return sorted(f"gs://{bucket}/{n}" for n in names if n.startswith(name) and "/.tmp-" not in f"/{n}")

    def download_file(self, uri: str, local: Path) -> None:
        shutil.copyfile(self.path(uri), local)
