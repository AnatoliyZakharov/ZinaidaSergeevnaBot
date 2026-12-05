from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
import neuroday_telegram_link as links


class TelegramLinkTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize()
        links.prepare(self.workspace)
        with self.workspace.connect(write=True) as db:
            self.a = self.workspace.issue_session(db, 1)
            self.b = self.workspace.issue_session(db, 2)

    def start(self, account=1, session=None):
        return links.start(self.workspace, account, session or self.a, 81)["code"]

    def confirm(self, code, *, actor=91, bot=81, chat=None):
        links.confirm(self.workspace, bot_id=bot, sender=actor, private_chat=actor if chat is None else chat, code=code)

    def test_requires_two_confirmations_and_discards_code(self):
        code = self.start()
        self.assertNotIn(code.encode(), self.workspace.path.read_bytes())
        self.assertEqual(links.status(self.workspace, 1, self.a)["status"], "pending")
        with self.assertRaises(Rejected):
            links.finish(self.workspace, 1, self.a, 91)
        self.confirm(code)
        self.assertEqual(links.status(self.workspace, 1, self.a), {"status": "confirmed", "actor": "91"})
        with self.assertRaises(Rejected):
            self.confirm(code)
        for account, session, actor in ((1, self.a, 92), (2, self.b, 91), (1, self.b, 91)):
            with self.subTest(account=account, actor=actor), self.assertRaises(Rejected):
                links.finish(self.workspace, account, session, actor)
        links.finish(self.workspace, 1, self.a, "91")
        self.assertEqual(links.resolve_account(self.workspace, bot_id=81, sender=91, private_chat=91), 1)
        with self.assertRaises(Rejected):
            links.finish(self.workspace, 1, self.a, 91)
        links.disconnect(self.workspace, 1, self.a)
        with self.assertRaises(Rejected):
            links.resolve_account(self.workspace, bot_id=81, sender=91, private_chat=91)

    def test_rejects_wrong_chat_wrong_bot_and_stale_challenge(self):
        first = self.start()
        current = self.start()
        with self.assertRaises(Rejected):
            self.confirm(first)
        with self.assertRaises(Rejected):
            self.confirm(current, chat=-91)
        with self.assertRaises(Rejected):
            self.confirm(current, bot=82)
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE web_telegram_pending_links SET expires=0")
        with self.assertRaises(Rejected):
            self.confirm(current)
        last = self.start()
        self.workspace.logout(self.a)
        with self.assertRaises(Rejected):
            self.confirm(last)
        with self.workspace.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM web_telegram_pending_links").fetchone())

    def test_competing_spaces_cannot_bind_same_telegram_actor(self):
        self.confirm(self.start())
        self.confirm(self.start(2, self.b))

        def finish(account, session):
            try:
                links.finish(self.workspace, account, session, 91)
                return True
            except Rejected as denied:
                self.assertEqual(denied.status, 409)
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda args: finish(*args), ((1, self.a), (2, self.b))))
        self.assertEqual(sum(outcomes), 1)
        self.assertEqual(links.resolve_account(self.workspace, bot_id=81, sender=91, private_chat=91),
                         1 if outcomes[0] else 2)

    def test_different_web_session_does_not_inherit_pending_actor(self):
        self.confirm(self.start())
        with self.workspace.connect(write=True) as db:
            another = self.workspace.issue_session(db, 1)
        self.assertEqual(links.status(self.workspace, 1, another), {"status": "disconnected", "actor": None})
        with self.assertRaises(Rejected):
            links.finish(self.workspace, 1, another, 91)
