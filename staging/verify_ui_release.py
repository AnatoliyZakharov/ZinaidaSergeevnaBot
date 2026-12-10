"""Verify an offline signed Neuroday staging artifact before handing it to a deployer."""

import argparse
import hashlib
import json
from pathlib import Path
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

TARGET = "test.neuroday.online"
REPOSITORY = "AnatoliyZakharov/ZinaidaSergeevnaBot"
MANIFEST_FIELDS = {"schema", "target", "repository", "commit", "sequence", "sha256", "size"}
MAX_ARCHIVE = 64 * 1024 * 1024


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest field.")
        result[key] = value
    return result


def _read_bounded(path, maximum):
    with Path(path).open("rb") as stream:
        value = stream.read(maximum + 1)
    if len(value) > maximum:
        raise ValueError("Release metadata exceeds the size limit.")
    return value


def verify_release(manifest_path, signature_path, archive_path, public_key_path, *, last_sequence):
    """Return a verified receipt. This function performs no extraction or deployment."""
    if type(last_sequence) is not int or last_sequence < 0:
        raise ValueError("Invalid local sequence floor.")
    raw = _read_bounded(manifest_path, 4096)
    signature = _read_bounded(signature_path, 64)
    key = load_pem_public_key(_read_bounded(public_key_path, 1024))
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("The pinned key must be Ed25519.")
    try:
        key.verify(signature, raw)
    except InvalidSignature:
        raise ValueError("Invalid release signature.") from None
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if not isinstance(data, dict) or data.keys() != MANIFEST_FIELDS:
        raise ValueError("Invalid release manifest fields.")
    if (type(data["schema"]) is not int or data["schema"] != 1
            or data["target"] != TARGET or data["repository"] != REPOSITORY):
        raise ValueError("Unexpected release target or repository.")
    if (type(data["sequence"]) is not int or not last_sequence < data["sequence"] < 2**63):
        raise ValueError("Release sequence is stale or invalid.")
    if (not isinstance(data["commit"], str) or not re.fullmatch(r"[a-f0-9]{40}", data["commit"])
            or not isinstance(data["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", data["sha256"])
            or type(data["size"]) is not int or not 1 <= data["size"] <= MAX_ARCHIVE):
        raise ValueError("Invalid release digest, size or commit.")
    digest = hashlib.sha256()
    remaining = data["size"]
    with Path(archive_path).open("rb") as stream:
        while remaining:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                raise ValueError("Release archive is incomplete.")
            digest.update(block)
            remaining -= len(block)
        if stream.read(1) or digest.hexdigest() != data["sha256"]:
            raise ValueError("Release archive does not match the manifest.")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-key", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--signature", required=True)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--last-sequence", required=True, type=int)
    args = parser.parse_args()
    try:
        receipt = verify_release(args.manifest, args.signature, args.archive, args.public_key,
                                 last_sequence=args.last_sequence)
    except (OSError, ValueError):
        parser.exit(1, "Release verification failed.\n")
    print(json.dumps({field: receipt[field] for field in ("commit", "sequence", "sha256")}))


if __name__ == "__main__":
    main()
