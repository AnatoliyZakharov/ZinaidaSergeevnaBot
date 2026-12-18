"""
Тесты #44: OAuth `code` и `state` не попадают в логи.

Поднимается локальный aiohttp-сервер с обработчиком-заглушкой на
/oauth/callback; класс журнала берётся из main.py через AST (бот не
импортируется, сети и секретов нет).  Значения code/state — случайные.
Запуск: python test_oauth_access_log.py  (также входит в python test_smoke.py)
"""
import ast
import asyncio
import io
import logging
import secrets
import warnings

from aiohttp import ClientSession, web
from aiohttp.abc import AbstractAccessLogger

import test_smoke as _ts


def _load_safe_logger():
    src = (_ts.REPO_ROOT / "main.py").read_text(encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(src)
    nodes = [n for n in tree.body
             if isinstance(n, ast.ClassDef) and n.name == "_SafeAccessLogger"]
    assert nodes, "в main.py нет _SafeAccessLogger"
    ns = {"AbstractAccessLogger": AbstractAccessLogger}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "main.py", "exec"), ns)
    return ns["_SafeAccessLogger"]


def _request_callback(access_log_class=None):
    """GET /oauth/callback?code=…&state=… через реальный AppRunner; вернуть
    (лог, code, state)."""
    code, state = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    app = web.Application()
    app.router.add_get("/oauth/callback", lambda r: web.Response(text="ok"))
    kwargs = {"access_log_class": access_log_class} if access_log_class else {}

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    log = logging.getLogger("aiohttp.access")
    saved = (log.level, log.propagate)
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    async def run():
        # Как в main.py: web.AppRunner + TCPSite (порт выбирает ОС)
        runner = web.AppRunner(app, **kwargs)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port}/oauth/callback",
                                       params={"code": code, "state": state}) as resp:
                    assert resp.status == 200
        finally:
            await runner.cleanup()
    try:
        asyncio.run(run())
    finally:
        log.removeHandler(handler)
        log.setLevel(saved[0])
        log.propagate = saved[1]
    return buf.getvalue(), code, state


def test_default_access_log_leaks():
    """Контроль: стандартный журнал aiohttp пишет code и state."""
    out, code, state = _request_callback()
    assert code in out and state in out, out


def test_safe_access_log_has_no_query():
    out, code, state = _request_callback(_load_safe_logger())
    assert code not in out and state not in out, out
    assert "code=" not in out and "state=" not in out, out
    assert "GET /oauth/callback 200" in out, out


def test_runner_uses_safe_logger():
    src = (_ts.REPO_ROOT / "main.py").read_text(encoding="utf-8")
    assert "web.AppRunner(web_app, access_log_class=_SafeAccessLogger)" in src
    assert src.count("web.AppRunner(") == 1, "другой AppRunner без безопасного журнала"


def test_auth_does_not_log_state():
    src = (_ts.REPO_ROOT / "auth.py").read_text(encoding="utf-8")
    assert "state=%s" not in src and "state=%r" not in src
    assert 'logger.warning("OAuth: неизвестный или просроченный state")' in src


TESTS = [
    (test_default_access_log_leaks, "Логи #44: контроль — стандартный access log пишет query"),
    (test_safe_access_log_has_no_query, "Логи #44: access log без code и state"),
    (test_runner_uses_safe_logger, "Логи #44: AppRunner использует безопасный журнал"),
    (test_auth_does_not_log_state, "Логи #44: auth.py не пишет значение state"),
]


if __name__ == "__main__":
    failed = []
    for fn, label in TESTS:
        try:
            fn()
            print(f"  ✓ {label}")
        except AssertionError as e:
            print(f"  ✗ {label}: {e}")
            failed.append(label)
    raise SystemExit(1 if failed else 0)
