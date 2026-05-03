from __future__ import annotations

import hashlib
import mimetypes
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class StoredArtifact:
    storage_path: str
    sha256: str
    bytes: int
    mime: str
    created_utc: str


class ArtifactStore:
    def put_file(self, source_path: Path, destination_key: str) -> StoredArtifact:
        raise NotImplementedError


class LocalFilesystemArtifactStore(ArtifactStore):
    """
    Local artifact writer for phase-0 development.

    Writes artifacts under a deterministic root path so API/UI can drill into
    persisted outputs without worker-local temp dependencies.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def put_file(self, source_path: Path, destination_key: str) -> StoredArtifact:
        if not source_path.exists():
            raise FileNotFoundError(f"Artifact source does not exist: {source_path}")

        dst = self.root / destination_key
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, dst)

        mime = mimetypes.guess_type(str(dst))[0] or "application/octet-stream"
        return StoredArtifact(
            storage_path=str(dst),
            sha256=file_sha256(dst),
            bytes=dst.stat().st_size,
            mime=mime,
            created_utc=_utc_now_iso(),
        )
