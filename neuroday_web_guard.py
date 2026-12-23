"""Authority of a Web request or worker, rechecked inside every database transaction.

HTTP handlers check the session and CSRF before they start working, but the write happens
later, in another transaction: a logout, an expiry or an id migration may come in between.
GuardedWorkspace closes that gap in one place. Whatever module opens a transaction, the
authority of the current request is verified again on that same connection; a write without
any authority is refused, so a new handler cannot forget the check.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import hmac
import time

from demo_core import Rejected, Workspace, _ID_FLOOR_MARKER, digest

# aiohttp serves consecutive requests of one connection in one task, hence request_scope().
# asyncio.to_thread and create_task copy the context, so the authority follows the work.
_AUTHORITY = ContextVar("neuroday_web_authority", default=None)


def generation(db):
    """Id generation of the database: demo_core moves it when old ids may be reused."""
    row = db.execute("SELECT last FROM web_id_floor WHERE tbl=?", (_ID_FLOOR_MARKER,)).fetchone()
    return None if row is None else row[0]


class GuardedWorkspace(Workspace):
    """A prepared workspace whose transactions always carry a verified authority."""

    def __init__(self, workspace):
        super().__init__(workspace.path)
        with workspace.connect() as db:
            self.generation = generation(db)
        if self.generation is None:
            raise ValueError("Prepare the workspace before serving it.")

    def is_current(self):
        """False only when the database is known to have moved to another id generation."""
        try:
            with Workspace(self.path).connect() as db:
                return generation(db) == self.generation
        except Exception:
            return True  # busy or unreadable right now: the next transaction checks again

    def _check_generation(self, db):
        if generation(db) != self.generation:
            raise Rejected(503, "Сервис обновляется. Повторите запрос позже.")

    @contextmanager
    def connect(self, *, write=False, create=False):
        if create:
            raise ValueError("A served workspace cannot be created.")
        owner, check, writable = _AUTHORITY.get() or (None, None, False)
        if owner is not self:
            check, writable = None, False
        if write and not writable:
            raise Rejected(403, "Запись без проверенного доступа запрещена.")
        with super().connect(write=write) as db:
            if not write:
                db.execute("PRAGMA query_only = ON")
            if check is not None:
                check(db)
            yield db

    @contextmanager
    def request_scope(self):
        """Start without authority and drop whatever the request acquired."""
        token = _AUTHORITY.set(None)
        try:
            yield
        finally:
            _AUTHORITY.reset(token)

    def authorize_session(self, session, account, csrf, *, writable):
        """Bind the rest of this request to a live session of the account.

        csrf is the value the browser sent for a mutation, or None for a read."""
        token = digest(session)

        def check(db):
            self._check_generation(db)
            row = db.execute("SELECT csrf FROM sessions WHERE token=? AND account=? AND expires>?",
                             (token, account, int(time.time()))).fetchone()
            if row is None:
                raise Rejected(401, "Сессия завершена. Войдите в пространство.")
            if csrf is not None and not hmac.compare_digest(row["csrf"].encode(), csrf.encode()):
                raise Rejected(403, "Проверка CSRF не пройдена.")

        _AUTHORITY.set((self, check, writable))

    @contextmanager
    def system_scope(self):
        """For code that has no session by nature: startup, sign-in, OAuth callback, workers.

        Only the id generation is checked here. The caller proves the rest itself."""
        token = _AUTHORITY.set((self, self._check_generation, True))
        try:
            yield
        finally:
            _AUTHORITY.reset(token)
