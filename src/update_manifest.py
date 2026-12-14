"""Verify a release manifest before an update can be staged."""
import hashlib
import hmac
import json
import re
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def verify_update(payload: bytes, signature: bytes, trusted_key: Ed25519PublicKey,
                  artifact: Path, installed_version: str) -> str:
    """Return the verified version. The caller supplies its pinned public key."""
    if not 1 <= len(payload) <= 4096:
        raise ValueError("Invalid manifest size")
    trusted_key.verify(signature, payload)

    def version(value):
        if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value):
            raise ValueError("Invalid release version")
        return tuple(map(int, value.split(".")))

    data = json.loads(payload)
    if not isinstance(data, dict) or set(data) != {"version", "size", "sha256"}:
        raise ValueError("Invalid release manifest fields")
    if version(data["version"]) <= version(installed_version):
        raise ValueError("Update must be newer than the installed release")
    size = data["size"]
    expected_hash = data["sha256"]
    if type(size) is not int or not 1 <= size <= 1024**3:
        raise ValueError("Invalid update size")
    if not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
        raise ValueError("Invalid update hash")
    if artifact.is_symlink() or artifact.stat().st_size != size:
        raise ValueError("Update file size or type does not match")
    digest = hashlib.sha256()
    with artifact.open("rb") as stream:
        remaining = size
        while remaining:
            block = stream.read(min(1024**2, remaining))
            if not block:
                raise ValueError("Update file was truncated")
            digest.update(block)
            remaining -= len(block)
        if stream.read(1) or not hmac.compare_digest(digest.hexdigest(), expected_hash):
            raise ValueError("Update file hash does not match")
    return data["version"]
