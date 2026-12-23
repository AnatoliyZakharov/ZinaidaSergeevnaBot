import secrets
import tempfile
import unittest
from pathlib import Path

import demo_otp
from demo_core import Rejected, Workspace


class OTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Workspace(Path(tmp.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        demo_otp.prepare(self.workspace)
        self.key = secrets.token_bytes(32)
        self.inbox = {}

    def start(self, email):
        return demo_otp.start(self.workspace, email, self.inbox.__setitem__, self.key)

    def verify(self, email, challenge, code):
        return demo_otp.verify(self.workspace, email, challenge, code, self.key)

    def test_code_is_single_use_and_creates_a_personal_workspace(self):
        email = "anna@neuroday.test"
        challenge = self.start(email)
        session = self.verify(email, challenge, self.inbox[email])
        user, _, name = self.workspace.session(session)
        self.assertEqual(name, "anna")
        self.assertEqual(self.workspace.items(user, "tasks"), [])
        with self.assertRaises(Rejected):
            self.verify(email, challenge, self.inbox[email])
        second_email = "boris@neuroday.test"
        second = self.start(second_email)
        second_user, *_ = self.workspace.session(self.verify(second_email, second, self.inbox[second_email]))
        self.assertNotEqual(user, second_user)

    def test_cooldown_wrong_attempts_and_domain(self):
        with self.assertRaises(Rejected):
            self.start("anna@example.com")
        email = "anna@neuroday.test"
        challenge = self.start(email)
        with self.assertRaises(Rejected) as denied:
            self.start(email)
        self.assertEqual(denied.exception.status, 429)
        right = self.inbox[email]
        wrong = f"{(int(right) + 1) % 1_000_000:06d}"
        for _ in range(5):
            with self.assertRaises(Rejected):
                self.verify(email, challenge, wrong)
        with self.assertRaises(Rejected):
            self.verify(email, challenge, right)


if __name__ == "__main__":
    unittest.main()
