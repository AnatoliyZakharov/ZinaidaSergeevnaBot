import hashlib
import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from staging.ui_release_intake import REQUIRED, stage_release
from staging.verify_ui_release import REPOSITORY, TARGET


class UiReleaseIntakeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.archive = base / "release.tar.gz"
        self.manifest = base / "manifest.json"
        self.signature = base / "manifest.sig"
        self.key = base / "release.pem"
        self.spool = base / "spool"
        self.spool.mkdir(mode=0o700)
        self.signer = Ed25519PrivateKey.generate()
        self.key.write_bytes(self.signer.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))

    def bundle(self, extra=None):
        with tarfile.open(self.archive, "w:gz") as archive:
            for name in sorted(REQUIRED):
                entry = tarfile.TarInfo(name)
                entry.size = 4
                archive.addfile(entry, io.BytesIO(b"test"))
            if extra is not None:
                archive.addfile(extra)
        data = self.archive.read_bytes()
        manifest = json.dumps({"schema": 1, "target": TARGET, "repository": REPOSITORY, "commit": "a" * 40,
                               "sequence": 3, "sha256": hashlib.sha256(data).hexdigest(),
                               "size": len(data)}).encode()
        self.manifest.write_bytes(manifest)
        self.signature.write_bytes(self.signer.sign(manifest))

    def stage(self):
        return stage_release(self.spool, self.manifest, self.signature, self.archive, self.key, last_sequence=2)

    def test_publishes_separately_and_cannot_replace(self):
        self.bundle()
        staged = self.stage()
        self.assertEqual(staged.stat().st_mode & 0o777, 0o700)
        self.assertEqual((staged / "source/demo_web/neuroday.html").read_bytes(), b"test")
        with self.assertRaises(FileExistsError):
            self.stage()

    def test_rejects_traversal_links_and_tampering(self):
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc"
        for entry in (tarfile.TarInfo("../outside"), link):
            self.bundle(entry)
            with self.assertRaises(ValueError):
                self.stage()
            self.assertEqual(list(self.spool.iterdir()), [])
        self.bundle()
        self.archive.write_bytes(self.archive.read_bytes() + b"x")
        with self.assertRaises(ValueError):
            self.stage()
        self.assertEqual(list(self.spool.iterdir()), [])
