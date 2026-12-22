"""Application commands for the isolated personal workspace prototype."""
import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from my_tasks import ST_CANCELLED, ST_DONE, ST_IN_WORK, ST_UNVERIFIED

STATUSES = (ST_IN_WORK, ST_DONE, ST_CANCELLED)
TABLES = {
    "tasks": ("title", "status"),
    "schedule": ("title", "starts_at"),
}
SCHEMA_ID = 1514753601
FIXTURE_SCHEMA_ID = 1514753602
SESSION_SECONDS = 3600
LINK_SECONDS = 300


class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def digest(secret):
    if not isinstance(secret, str) or not 1 <= len(secret) <= 128:
        raise Rejected(400, "Недопустимый код.")
    return hashlib.sha256(secret.encode()).hexdigest()


_ID_FLOOR_TABLES = ("tasks", "schedule")


# Existing databases lose the history of ids deleted before the floor existed, so a
# migration moves to a new generation: new ids start far above the current maximum and
# all sessions and links are dropped. Requests prepared before the migration carry a
# session/CSRF pair that no longer exists, so no stale id+version request can arrive.
_ID_FLOOR_UPGRADE_GAP = 1_000_000
_ID_FLOOR_GENERATION = 2
_ID_FLOOR_MARKER = "__generation"
_SQLITE_MAX_ID = 2**63 - 1


def ensure_id_floor(db, *, fresh=False):
    """Never reuse ids of deleted tasks/events: a stale id+version request must not hit a new row.

    SQLite reuses the largest deleted INTEGER PRIMARY KEY. Deletions raise a per-table floor,
    new rows take ids above it (next_id), and a trigger aborts any insert that would reuse one.
    fresh=True only for a database created in the same transaction (nothing was deleted yet).
    """
    db.execute("CREATE TABLE IF NOT EXISTS web_id_floor (tbl TEXT PRIMARY KEY, last INTEGER NOT NULL)")
    marker = db.execute("SELECT last FROM web_id_floor WHERE tbl=?", (_ID_FLOOR_MARKER,)).fetchone()
    if marker is None or marker[0] < _ID_FLOOR_GENERATION:
        gap = 0 if fresh else _ID_FLOOR_UPGRADE_GAP
        for table in _ID_FLOOR_TABLES:
            top = db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
            known = db.execute("SELECT last FROM web_id_floor WHERE tbl=?", (table,)).fetchone()
            floor = max(top, known[0] if known else 0) + gap
            if floor >= _SQLITE_MAX_ID - 1:
                raise RuntimeError("id range of the workspace is exhausted")
            db.execute("""INSERT INTO web_id_floor VALUES (?, ?)
                ON CONFLICT(tbl) DO UPDATE SET last=excluded.last""", (table, floor))
        if not fresh:
            db.execute("DELETE FROM sessions")
            db.execute("DELETE FROM links")
        db.execute("""INSERT INTO web_id_floor VALUES (?, ?)
            ON CONFLICT(tbl) DO UPDATE SET last=excluded.last""", (_ID_FLOOR_MARKER, _ID_FLOOR_GENERATION))
    for table in _ID_FLOOR_TABLES:
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS web_id_floor_{table}_delete AFTER DELETE ON {table}
            BEGIN
                UPDATE web_id_floor SET last = MAX(last, OLD.id) WHERE tbl = '{table}';
            END""")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS web_id_floor_{table}_insert AFTER INSERT ON {table}
            WHEN NEW.id <= COALESCE((SELECT last FROM web_id_floor WHERE tbl = '{table}'), 0)
            BEGIN
                SELECT RAISE(ABORT, 'id of a deleted row must not be reused');
            END""")


def next_id(db, table):
    if table not in _ID_FLOOR_TABLES:
        raise ValueError(table)
    ensure_id_floor(db)
    floor = db.execute("SELECT last FROM web_id_floor WHERE tbl=?", (table,)).fetchone()[0]
    top = db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
    value = max(top, floor) + 1
    if value >= _SQLITE_MAX_ID:
        raise RuntimeError("id range of the workspace is exhausted")
    return value


class Workspace:
    """A separate SQLite database with no external integrations or credentials."""

    def __init__(self, path):
        self.path = Path(path).absolute()

    @contextmanager
    def connect(self, *, write=False, create=False):
        if self.path.is_symlink():
            raise ValueError("Symlinks are unsupported for the demo database.")
        mode = "rwc" if create else "rw"
        connection = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            if not create:
                marker = connection.execute("PRAGMA application_id").fetchone()[0]
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if marker not in {SCHEMA_ID, FIXTURE_SCHEMA_ID} or version != 1:
                    raise ValueError("Only a ZINA-SAAS-002 demo database is supported.")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def fixture_writes_enabled(self):
        with self.connect() as db:
            return db.execute("PRAGMA application_id").fetchone()[0] == FIXTURE_SCHEMA_ID

    def require_fixture_writes(self):
        if not self.fixture_writes_enabled():
            raise Rejected(403, "Команда требует отдельную SQLite, созданную с --allow-fixtures.")

    def require_private_preview(self):
        if self.fixture_writes_enabled():
            raise Rejected(403, "Базу синтетических фикстур нельзя использовать на закрытом стенде.")

    def initialize(self, *, allow_fixtures=False):
        # Exclusive creation guards against invoking setup on legacy SQLite.
        self.path.touch(mode=0o600, exist_ok=False)
        marker = FIXTURE_SCHEMA_ID if allow_fixtures else SCHEMA_ID
        with self.connect(create=True) as db:
            db.executescript(f"""
                BEGIN;
                PRAGMA application_id = {marker};
                PRAGMA user_version = 1;
                CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE spaces (
                    id INTEGER PRIMARY KEY,
                    owner INTEGER NOT NULL UNIQUE REFERENCES accounts(id)
                );
                CREATE TABLE links (
                    code TEXT PRIMARY KEY, browser TEXT NOT NULL, account INTEGER NOT NULL
                        REFERENCES accounts(id),
                    expires INTEGER NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE sessions (
                    token TEXT PRIMARY KEY, csrf TEXT NOT NULL,
                    account INTEGER NOT NULL REFERENCES accounts(id), expires INTEGER NOT NULL
                );
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY, space INTEGER NOT NULL REFERENCES spaces(id),
                    title TEXT NOT NULL, status TEXT NOT NULL,
                    external_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(space, external_id)
                );
                CREATE TABLE schedule (
                    id INTEGER PRIMARY KEY, space INTEGER NOT NULL REFERENCES spaces(id),
                    title TEXT NOT NULL, starts_at TEXT NOT NULL,
                    external_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(space, external_id)
                );
            """)
            for actor, name in [(1, "Анна"), (2, "Борис")]:
                db.execute("INSERT INTO accounts VALUES (?, ?)", (actor, name))
                db.execute("INSERT INTO spaces VALUES (?, ?)", (actor, actor))
                for suffix, title in enumerate(("Сверить план недели", "Подготовить протокол",
                                                "Ответить на письмо"), 1):
                    db.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, 1)",
                               (actor * 100 + suffix, actor, f"{title} · {name}", ST_IN_WORK,
                                f"fixture:task:{suffix}"))
                for suffix, title in enumerate(("Утреннее планирование", "Встреча по проекту"), 1):
                    db.execute("INSERT INTO schedule VALUES (?, ?, ?, ?, ?, 1)",
                               (actor * 100 + suffix, actor, f"{title} · {name}",
                                f"2026-12-0{suffix + 2}T10:00", f"fixture:event:{suffix}"))
            ensure_id_floor(db, fresh=True)

    @staticmethod
    def actor(db, account):
        row = db.execute(
            "SELECT accounts.name, spaces.id AS space FROM accounts JOIN spaces "
            "ON spaces.owner = accounts.id WHERE accounts.id = ?", (account,),
        ).fetchone()
        if row is None:
            raise Rejected(403, "Доступ к пространству закрыт.")
        return row

    def prepare_email_auth(self):
        with self.connect(write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS demo_email_credentials (
                    email TEXT PRIMARY KEY,
                    account INTEGER NOT NULL UNIQUE REFERENCES accounts(id),
                    salt BLOB NOT NULL,
                    verifier BLOB NOT NULL
                )
            """)
            ensure_id_floor(db)

    def email_auth(self, email, password, *, register=False, previous_token=None):
        address = email.strip().lower() if isinstance(email, str) else ""
        if not re.fullmatch(r"[a-z0-9][a-z0-9._+-]{0,62}@example[.]test", address):
            raise Rejected(400, "Введите тестовый адрес вида anna@example.test.")
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise Rejected(400, "Пароль должен содержать от 12 до 128 символов.")

        with self.connect(write=True) as db:
            row = db.execute(
                "SELECT account, salt, verifier FROM demo_email_credentials WHERE email = ?",
                (address,),
            ).fetchone()
            salt = secrets.token_bytes(16) if row is None else row["salt"]
            verifier = hashlib.scrypt(
                password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2
            )
            if register:
                if row is not None:
                    raise Rejected(409, "Этот тестовый адрес уже зарегистрирован.")
                name = address.split("@", 1)[0]
                account = db.execute("INSERT INTO accounts (name) VALUES (?) RETURNING id",
                                     (name,)).fetchone()[0]
                space = db.execute("INSERT INTO spaces (owner) VALUES (?) RETURNING id",
                                   (account,)).fetchone()[0]
                db.execute("INSERT INTO demo_email_credentials VALUES (?, ?, ?, ?)",
                           (address, account, salt, verifier))
                db.execute("INSERT INTO tasks (id, space, title, status, external_id) VALUES (?, ?, ?, ?, ?)",
                           (next_id(db, "tasks"), space, "Сверить план недели", ST_IN_WORK, "sample:task"))
                db.execute("INSERT INTO schedule (id, space, title, starts_at, external_id) VALUES (?, ?, ?, ?, ?)",
                           (next_id(db, "schedule"), space, "Утреннее планирование", "2026-12-03T10:00", "sample:event"))
            else:
                if row is None or not secrets.compare_digest(verifier, row["verifier"]):
                    raise Rejected(401, "Адрес или пароль не подошёл.")
                account = row["account"]
            return self.issue_session(db, account, previous_token)

    @staticmethod
    def issue_session(db, account, previous_token=None):
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
        if previous_token:
            db.execute("DELETE FROM sessions WHERE token=?", (digest(previous_token),))
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                   (digest(token), csrf, account, now + SESSION_SECONDS))
        return token

    def start_link(self, account):
        if type(account) is not int or account not in (1, 2):
            raise Rejected(400, "Выберите тестовый профиль.")
        code = secrets.token_urlsafe(18)
        browser = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.connect(write=True) as db:
            self.actor(db, account)
            db.execute("DELETE FROM links WHERE expires <= ?", (now,))
            db.execute("INSERT INTO links VALUES (?, ?, ?, ?, 0)",
                       (digest(code), digest(browser), account, now + LINK_SECONDS))
        return {"code": code, "browser_secret": browser}

    def confirm_link(self, account, code):
        with self.connect(write=True) as db:
            if db.execute(
                "UPDATE links SET confirmed=1 WHERE code=? AND account=? AND confirmed=0 "
                "AND expires>?", (digest(code), account, int(time.time())),
            ).rowcount != 1:
                raise Rejected(403, "Код недействителен для этого профиля.")

    def finish_link(self, code, browser, previous_token=None):
        now = int(time.time())
        with self.connect(write=True) as db:
            row = db.execute("DELETE FROM links WHERE code=? AND browser=? AND confirmed=1 "
                             "AND expires>? RETURNING account",
                             (digest(code), digest(browser), now)).fetchone()
            if row is None:
                raise Rejected(403, "Подтвердите код в Telegram или начните новую привязку.")
            return self.issue_session(db, row["account"], previous_token)

    def session(self, token):
        if not token:
            raise Rejected(401, "Войдите в пространство.")
        with self.connect() as db:
            row = db.execute("SELECT account, csrf FROM sessions WHERE token=? AND expires>?",
                             (digest(token), int(time.time()))).fetchone()
            if row is None:
                raise Rejected(401, "Войдите в пространство.")
            actor = self.actor(db, row["account"])
            return row["account"], row["csrf"], actor["name"]

    def logout(self, token):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE token=?", (digest(token),))

    def items(self, account, table, *, query="", status=""):
        fields = TABLES[table]
        if len(query) > 160 or status and (table != "tasks" or status not in STATUSES):
            raise Rejected(400, "Недопустимый фильтр.")
        with self.connect() as db:
            space = self.actor(db, account)["space"]
            return self._read_items(db, space, table, fields, query, status)

    @staticmethod
    def _read_items(db, space, table, fields, query="", status=""):
        sql = f"SELECT id, {', '.join(fields)}, version FROM {table} WHERE space=?"
        params = [space]
        if status:
            sql += " AND status=?"
            params.append(status)
        order = "starts_at, id" if table == "schedule" else "id"
        rows = db.execute(sql + f" ORDER BY {order}", params)
        return [dict(row) for row in rows if query.casefold() in row["title"].casefold()]

    def snapshot(self, account):
        """Read a projection of both lists from one scoped SQLite snapshot."""
        with self.connect() as db:
            db.execute("BEGIN")
            space = self.actor(db, account)["space"]
            return {table: self._read_items(db, space, table, fields)
                    for table, fields in TABLES.items()}

    def export(self, account):
        return self.snapshot(account)

    def edit(self, account, table, item_id, values):
        """One application command used by HTTP and Telegram; never calls providers."""
        fields = TABLES[table]
        version = values.get("version")
        if type(version) is not int or not 1 <= version < 2**63 - 1:
            raise Rejected(400, "Укажите версию записи.")
        updates = {key: value for key, value in values.items() if key != "version"}
        if not updates or updates.keys() - set(fields):
            raise Rejected(400, "Недопустимые поля.")
        if "title" in updates:
            title = updates["title"]
            if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160:
                raise Rejected(400, "Введите название до 160 символов.")
            updates["title"] = title.strip()
        if "status" in updates and updates["status"] not in STATUSES:
            raise Rejected(400, "Выберите допустимый статус.")
        if "starts_at" in updates:
            date = updates["starts_at"]
            try:
                if not isinstance(date, str) or datetime.fromisoformat(date).isoformat(
                    timespec="minutes"
                ) != date or len(date) != 16:
                    raise ValueError
            except ValueError:
                raise Rejected(400, "Введите дату и время.") from None
        with self.connect(write=True) as db:
            space = self.actor(db, account)["space"]
            found = db.execute(f"SELECT * FROM {table} WHERE space=? AND id=?",
                               (space, item_id)).fetchone()
            if found is None:
                raise Rejected(404, "Запись не найдена.")
            if table == "tasks" and found["status"] == ST_UNVERIFIED:
                raise Rejected(400, "Сначала подтвердите импортированную задачу.")
            if found["version"] != version:
                raise Rejected(409, "Запись уже изменилась. Обновите список.")
            assignments = ", ".join(f"{key}=?" for key in updates)
            row = db.execute(
                f"UPDATE {table} SET {assignments}, version=version+1 "
                f"WHERE space=? AND id=? AND version=? RETURNING id, {', '.join(fields)}, version",
                (*updates.values(), space, item_id, version),
            ).fetchone()
            return dict(row)

    def run_background(self, account, item_id, version, status):
        """Fixture-only job uses the principal bound by the caller and the same CAS."""
        return self.edit(account, "tasks", item_id, {"version": version, "status": status})
