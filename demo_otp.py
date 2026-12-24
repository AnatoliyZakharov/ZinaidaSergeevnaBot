"""One-time codes for synthetic addresses in an isolated Neuroday preview."""
import hashlib
import hmac
import re
import secrets
import time

from demo_core import Rejected, require_fixture


def address_of(value):
    email = value.strip().lower() if isinstance(value, str) else ""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._+-]{0,62}@neuroday\.test", email):
        raise Rejected(400, "Введите тестовый адрес на neuroday.test.")
    return email


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS demo_otp (
            email TEXT PRIMARY KEY, challenge TEXT NOT NULL, verifier TEXT NOT NULL,
            requested INTEGER NOT NULL, expires INTEGER NOT NULL, attempts INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_otp_accounts (
            email TEXT PRIMARY KEY, account INTEGER NOT NULL UNIQUE REFERENCES accounts(id))""")

        db.execute("""CREATE TABLE IF NOT EXISTS demo_assistant_profile (
            account INTEGER PRIMARY KEY REFERENCES accounts(id),
            portrait TEXT NOT NULL, name TEXT NOT NULL)""")


def assistant_profile(workspace, account):
    with workspace.connect() as db:
        row = db.execute("SELECT portrait, name FROM demo_assistant_profile WHERE account=?",
                         (account,)).fetchone()
        return dict(row) if row is not None else None


def save_assistant(workspace, account, portrait, name):
    if portrait not in ("female", "male") or not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise Rejected(400, "Выберите образ и укажите имя до 60 символов.")
    with workspace.connect(write=True) as db:
        workspace.actor(db, account)
        db.execute("""INSERT INTO demo_assistant_profile VALUES (?, ?, ?)
                      ON CONFLICT(account) DO UPDATE SET portrait=excluded.portrait, name=excluded.name""",
                   (account, portrait, name.strip()))


def start(workspace, value, deliver, key):
    email = address_of(value)
    token = secrets.token_urlsafe(24)
    code = f"{secrets.randbelow(1_000_000):06}"
    verifier = hmac.new(key, (token + code).encode(), hashlib.sha256).hexdigest()
    with workspace.connect(write=True) as db:
        require_fixture(db)
        now = int(time.time())  # after the wait for the lock
        known = db.execute("SELECT account FROM demo_otp_accounts WHERE email=?", (email,)).fetchone()
        if known is not None:
            workspace.actor(db, known["account"])  # no code for an account whose access is closed
        previous = db.execute("SELECT requested FROM demo_otp WHERE email=?", (email,)).fetchone()
        if previous is not None and now - previous["requested"] < 45:
            raise Rejected(429, "Запросить новый код можно через 45 секунд.")
        db.execute("DELETE FROM demo_otp WHERE expires <= ?", (now,))
        db.execute("INSERT OR REPLACE INTO demo_otp VALUES (?, ?, ?, ?, ?, 5)",
                   (email, token, verifier, now, now + 300))
        deliver(email, code)
    return token


def verify(workspace, value, challenge, code, key, previous_token=None):
    email = address_of(value)
    if not isinstance(challenge, str) or not re.fullmatch(r"[\w-]{32}", challenge, re.ASCII):
        raise Rejected(400, "Неверный запрос.")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise Rejected(400, "Введите шесть цифр.")
    actual = hmac.new(key, (challenge + code).encode(), hashlib.sha256).hexdigest()
    token = None
    with workspace.connect(write=True) as db:
        require_fixture(db)
        row = db.execute(
            "SELECT verifier FROM demo_otp WHERE email=? AND challenge=? AND expires>? AND attempts>0",
            (email, challenge, int(time.time())),
        ).fetchone()
        if row is not None:
            if not hmac.compare_digest(row["verifier"], actual):
                db.execute("UPDATE demo_otp SET attempts=attempts-1 WHERE email=?", (email,))
            else:
                db.execute("DELETE FROM demo_otp WHERE email=?", (email,))
                account = db.execute("SELECT account FROM demo_otp_accounts WHERE email=?", (email,)).fetchone()
                if account is None:
                    account_id = workspace.create_account(db, email.split("@")[0])
                    db.execute("INSERT INTO demo_otp_accounts VALUES (?,?)", (email, account_id))
                else:
                    account_id = account["account"]
                token = workspace.issue_session(db, account_id, previous_token)
    if token is None:
        raise Rejected(403, "Код неверен или истёк. Проверьте код или запросите новый.")
    return token
