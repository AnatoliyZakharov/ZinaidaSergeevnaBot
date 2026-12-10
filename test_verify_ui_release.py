import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from staging.verify_ui_release import REPOSITORY, TARGET, verify_release


class VerifyUiReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.manifest, self.signature, self.archive, self.public = (
            base / name for name in ("manifest.json", "signature", "archive.tar.gz", "public.pem")
        )
        self.key = Ed25519PrivateKey.generate()
        self.public.write_bytes(self.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
        payload = b"synthetic release"
        self.archive.write_bytes(payload)
        self.data = {"schema": 1, "target": TARGET, "repository": REPOSITORY, "commit": "a" * 40,
                     "sequence": 3, "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
        self.sign()

    def sign(self, raw=None):
        raw = json.dumps(self.data).encode() if raw is None else raw
        self.manifest.write_bytes(raw)
        self.signature.write_bytes(self.key.sign(raw))

    def verify(self, floor=2):
        return verify_release(self.manifest, self.signature, self.archive, self.public, last_sequence=floor)

    def test_exact_artifact_and_sequence(self):
        self.assertEqual(self.verify(), self.data)
        with self.assertRaises(ValueError):
            self.verify(3)
        self.archive.write_bytes(b"synthetic releasE")
        with self.assertRaises(ValueError):
            self.verify()

    def test_unsigned_edits_wrong_target_and_duplicate_fields_are_rejected(self):
        self.manifest.write_bytes(self.manifest.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            self.verify()
        self.sign(self.manifest.read_bytes().strip()[:-1] + b', "sequence": 4}')
        with self.assertRaises(ValueError):
            self.verify()
        self.data["target"] = "production.example.test"
        self.sign()
        with self.assertRaises(ValueError):
            self.verify()
