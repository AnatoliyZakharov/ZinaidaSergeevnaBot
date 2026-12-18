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


def _redacting_formatter():
    from test_log_security import _load_log_config
    ns = _load_log_config()
    return ns["_RedactingFormatter"](ns["LOG_FORMAT"])


def test_formatter_masks_oauth_query():
    """Сообщение и traceback: значения code/state маскируются, прочее цело."""
    fmt = _redacting_formatter()
    code, state = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    url = f"GET /oauth/callback?code={code}&state={state}&scope=calendar HTTP/1.1"
    try:
        raise ValueError(f"Bad request line: {url!r}")
    except ValueError:
        import sys
        rec = logging.LogRecord("aiohttp.server", logging.ERROR, __file__, 1,
                                "Error handling request %s", (url,), sys.exc_info())
    out = fmt.format(rec)
    assert code not in out and state not in out, out
    assert out.count("code=<redacted>") == 2 and "scope=calendar" in out, out
    for leak in (f"?%63ode={code}&st%61te={state}", f"%3Fcode%3D{code}%26state%3D{state}",
                 f"code={code}&grant_type=authorization_code&state={state}",
                 f"/cb;code={code};state={state}", f"?CODE={code}&amp;STATE={state}",
                 f"?state={state}%2Fx&code={code}",
                 f"?%63ode=X%26{code}&state=Y%3B{state}",
                 f"?code=X,{code}&state=Y;{state}"):
        r = logging.LogRecord("x", logging.INFO, __file__, 1, "%s", (leak,), None)
        masked = fmt.format(r)
        assert code not in masked and state not in masked, masked
    plain = logging.LogRecord("x", logging.INFO, __file__, 1,
                              "decode error state of sync, code 42", (), None)
    assert fmt.format(plain).endswith("decode error state of sync, code 42")
    retry = logging.LogRecord("x", logging.INFO, __file__, 1,
                              "retry code=503, state=ready, attempt 2", (), None)
    # запятая и «;» — часть значения: лучше замаскировать лишнее, чем оставить хвост
    assert fmt.format(retry).endswith("retry code=<redacted> state=<redacted> attempt 2")


def test_malformed_request_not_leaked():
    """Реальный AppRunner: запрос с ошибкой формата, логи aiohttp на DEBUG
    через корневой обработчик с форматтером main.py — без code/state."""
    code, state = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(_redacting_formatter())
    root = logging.getLogger()
    saved_root = root.level
    names = ("aiohttp.server", "aiohttp.web", "aiohttp.access", "asyncio")
    saved = {n: logging.getLogger(n).level for n in names}
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    for n in names:
        logging.getLogger(n).setLevel(logging.DEBUG)
    app = web.Application()
    app.router.add_get("/oauth/callback", lambda r: web.Response(text="ok"))

    async def run():
        runner = web.AppRunner(app, access_log_class=_load_safe_logger())
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            for raw in (
                f"GET /oauth/callback?code={code}&state={state} HTTP/1.1\r\n"
                "Host: x\r\nBad Header Line\r\n\r\n",
                f"GET /oauth/callback?code={code}&state={state}\x01 HTTP/1.1\r\n\r\n",
                f"GET /oauth/callback?code={code}&state={state} HTTP/9.9\r\n\r\n",
                f"GET /oauth/callback?%63ode=X%26{code}&state=Y%3B{state} HTTP/9.9\r\n\r\n",
                f"GET /oauth/callback?code=X,{code}&state=Y;{state} HTTP/9.9\r\n\r\n",
                f"GET /oauth/callback?%63ode={code}&st%61te={state} HTTP/9.9\r\n\r\n",
            ):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(raw.encode("latin-1"))
                await writer.drain()
                await reader.read(4096)
                writer.close()
                await writer.wait_closed()
        finally:
            await runner.cleanup()
    try:
        asyncio.run(run())
    finally:
        root.removeHandler(handler)
        root.setLevel(saved_root)
        for n, lv in saved.items():
            logging.getLogger(n).setLevel(lv)
    out = buf.getvalue()
    # ошибки разбора действительно записаны (иначе тест ничего не доказывает)
    assert out.count("Error handling request") >= 5, out
    assert "Invalid char in url query" in out and "Invalid HTTP version" in out, out
    assert code not in out and state not in out, out


def test_access_log_path_not_decoded():
    """%0A в пути не превращается в перевод строки (подделка строк журнала)."""
    app = web.Application()
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    log = logging.getLogger("aiohttp.access")
    saved = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    async def run():
        runner = web.AppRunner(app, access_log_class=_load_safe_logger())
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /x%0AFAKE%20LINE HTTP/1.1\r\nHost: x\r\n\r\n")
            await writer.drain()
            await reader.read(4096)
            writer.close()
            await writer.wait_closed()
        finally:
            await runner.cleanup()
    try:
        asyncio.run(run())
    finally:
        log.removeHandler(handler)
        log.setLevel(saved)
    out = buf.getvalue()
    assert "GET /x%0AFAKE%20LINE " in out, out   # путь как пришёл, статус не важен
    assert "\nFAKE" not in out, out


TESTS = [
    (test_default_access_log_leaks, "Логи #44: контроль — стандартный access log пишет query"),
    (test_safe_access_log_has_no_query, "Логи #44: access log без code и state"),
    (test_runner_uses_safe_logger, "Логи #44: AppRunner использует безопасный журнал"),
    (test_auth_does_not_log_state, "Логи #44: auth.py не пишет значение state"),
    (test_formatter_masks_oauth_query, "Логи #44: форматтер маскирует code/state в сообщении и traceback"),
    (test_access_log_path_not_decoded, "Логи #44: путь в access log не декодируется (нет подделки строк)"),
    (test_malformed_request_not_leaked, "Логи #44: запрос с ошибкой формата — без code/state в логах aiohttp"),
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
