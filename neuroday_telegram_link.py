"""Private Telegram identity binding for the isolated Neuroday workspace."""

import secrets
import time

from demo_core import LINK_SECONDS, Rejected, digest


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_telegram_links (
            account INTEGER PRIMARY KEY REFERENCES accounts(id),
            bot INTEGER NOT NULL, actor INTEGER NOT NULL, generation TEXT NOT NULL, UNIQUE(bot, actor))""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_telegram_pending_links (
            account INTEGER PRIMARY KEY REFERENCES accounts(id),
            session TEXT NOT NULL REFERENCES sessions(token) ON DELETE CASCADE,
            code TEXT NOT NULL UNIQUE, expires INTEGER NOT NULL, bot INTEGER NOT NULL, actor INTEGER)""")


def _identity(value):
    return type(value) is int and 0 < value < 2**63


def _private_actor(bot_id, sender, private_chat):
    if not (_identity(bot_id) and _identity(sender) and type(private_chat) is int and sender == private_chat):
        raise Rejected(403, "Требуется подтверждённое сообщение из личного чата Telegram.")


def _session(db, account, session, now):
    if not session:
        raise Rejected(401, "Войдите в пространство.")
    session_key = digest(session)
    if db.execute("SELECT 1 FROM sessions WHERE token=? AND account=? AND expires>?",
                  (session_key, account, now)).fetchone() is None:
        raise Rejected(401, "Войдите в пространство.")
    return session_key


def start(workspace, account, session, bot_id):
    if not _identity(bot_id):
        raise Rejected(400, "Недопустимый бот Telegram.")
    code = secrets.token_urlsafe(18)
    now = int(time.time())
    expires = now + LINK_SECONDS
    with workspace.connect(write=True) as db:
        session_key = _session(db, account, session, now)
        if db.execute("SELECT 1 FROM web_telegram_links WHERE account=?", (account,)).fetchone():
            raise Rejected(409, "Сначала отключите прежнюю привязку Telegram.")
        db.execute("DELETE FROM web_telegram_pending_links WHERE expires<=? OR account=?", (now, account))
        db.execute("""INSERT INTO web_telegram_pending_links(account,session,code,expires,bot)
            VALUES (?,?,?,?,?)""", (account, session_key, digest(code), expires, bot_id))
    return {"code": code, "expires_at": expires}


def confirm(workspace, *, bot_id, sender, private_chat, code):
    """Confirm a one-time challenge from a server-authenticated private bot update."""
    _private_actor(bot_id, sender, private_chat)
    now = int(time.time())
    with workspace.connect(write=True) as db:
        updated = db.execute("""UPDATE web_telegram_pending_links AS p SET actor=?
            WHERE p.code=? AND p.bot=? AND p.expires>? AND p.actor IS NULL
            AND EXISTS (SELECT 1 FROM sessions s
                WHERE s.token=p.session AND s.account=p.account AND s.expires>?)
            AND NOT EXISTS (SELECT 1 FROM web_telegram_links l WHERE l.bot=p.bot AND l.actor=?)""",
            (sender, digest(code), bot_id, now, now, sender))
        if not updated.rowcount:
            raise Rejected(403, "Код Telegram недействителен или уже использован.")


def status(workspace, account, session):
    now = int(time.time())
    with workspace.connect() as db:
        db.execute("BEGIN")
        session_key = _session(db, account, session, now)
        binding = db.execute("SELECT actor FROM web_telegram_links WHERE account=?", (account,)).fetchone()
        if binding:
            return {"status": "connected", "actor": str(binding["actor"])}
        pending = db.execute("""SELECT actor FROM web_telegram_pending_links
            WHERE account=? AND session=? AND expires>?""", (account, session_key, now)).fetchone()
        if not pending:
            return {"status": "disconnected", "actor": None}
        actor = pending["actor"]
        return {"status": "confirmed" if actor is not None else "pending",
                "actor": str(actor) if actor is not None else None}


def finish(workspace, account, session, expected_actor):
    """Explicitly accept the actor seen after confirmation in this same Web session."""
    if isinstance(expected_actor, str) and 1 <= len(expected_actor) <= 19 and expected_actor.isascii() and expected_actor.isdecimal():
        expected_actor = int(expected_actor)
    if not _identity(expected_actor):
        raise Rejected(400, "Укажите подтверждённый аккаунт Telegram.")
    now = int(time.time())
    with workspace.connect(write=True) as db:
        session_key = _session(db, account, session, now)
        pending = db.execute("""SELECT bot FROM web_telegram_pending_links
            WHERE account=? AND session=? AND expires>? AND actor=?""",
            (account, session_key, now, expected_actor)).fetchone()
        if not pending:
            raise Rejected(409, "Подтвердите аккаунт Telegram или начните привязку заново.")
        inserted = db.execute("""INSERT INTO web_telegram_links(account,bot,actor,generation)
            VALUES (?,?,?,?) ON CONFLICT DO NOTHING""", (account, pending["bot"], expected_actor, secrets.token_hex(16)))
        if not inserted.rowcount:
            raise Rejected(409, "Привязка Telegram уже используется.")
        db.execute("DELETE FROM web_telegram_pending_links WHERE account=?", (account,))


def disconnect(workspace, account, session):
    with workspace.connect(write=True) as db:
        _session(db, account, session, int(time.time()))
        db.execute("DELETE FROM web_telegram_pending_links WHERE account=?", (account,))
        db.execute("DELETE FROM web_telegram_links WHERE account=?", (account,))


def resolve_account(workspace, *, bot_id, sender, private_chat):
    return resolve_binding(workspace, bot_id=bot_id, sender=sender, private_chat=private_chat)[0]


def resolve_binding(workspace, *, bot_id, sender, private_chat):
    """Resolve the Web actor from trusted private bot context without changing data."""
    _private_actor(bot_id, sender, private_chat)
    with workspace.connect() as db:
        binding = db.execute("SELECT account,generation FROM web_telegram_links WHERE bot=? AND actor=?",
                             (bot_id, sender)).fetchone()
        if binding is None:
            raise Rejected(403, "Привязка Telegram не подтверждена.")
        return binding["account"], binding["generation"]


def assert_binding(db, account, *, bot_id, sender, private_chat, generation=None):
    """Revalidate a previous lookup inside a task writer transaction."""
    _private_actor(bot_id, sender, private_chat)
    active = db.execute("SELECT generation FROM web_telegram_links WHERE account=? AND bot=? AND actor=?",
                        (account, bot_id, sender)).fetchone()
    if active is None or (generation is not None and active["generation"] != generation):
        raise Rejected(403, "Привязка Telegram не подтверждена.")
