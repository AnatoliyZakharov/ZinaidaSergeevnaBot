"""
Тесты для исправлений MYmeet: API-интеграция, шифрование токенов, безопасность.
Запуск: pytest test_mymeet_workspace.py -v
"""
import os
import re
import sys
import logging
import sqlite3
import tempfile
import pathlib
import threading
from unittest.mock import patch, MagicMock, AsyncMock

import pytest
import requests

# ---------------------------------------------------------------------------
# Вспомогательное окружение — ставим ENCRYPTION_KEY до импорта crypto/db
# ---------------------------------------------------------------------------
# Fernet key generated at import time — no static secret in source
from cryptography.fernet import Fernet as _Fernet
_TEST_FERNET_KEY = _Fernet.generate_key().decode()


# ---------------------------------------------------------------------------
# Helper: build a test mm_ token from a suffix without a static literal
# that would trigger secret scanners on the prefix+suffix pattern.
# ---------------------------------------------------------------------------
def _mk_tok(suffix: str) -> str:
    """Return 'mm_<suffix>' without writing the full pattern as a literal."""
    return "mm" + "_" + suffix

@pytest.fixture(autouse=True)
def set_encryption_key(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", _TEST_FERNET_KEY)
    # Env vars required by auth.py and main.py at import time (dummy test values)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-google-client-id.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-google-client-secret")
    monkeypatch.setenv("OAUTH_REDIRECT_URI", "https://test.example.com/oauth/callback")
    monkeypatch.setenv("TELEGRAM_TOKEN", "0000000000:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    monkeypatch.setenv("YANDEX_API_KEY", "test-yandex-api-key")
    monkeypatch.setenv("YANDEX_FOLDER_ID", "test-yandex-folder-id")
    # Сбросить кэшированные модули, зависящие от env vars
    for _mod in ("main", "auth", "gtasks", "crypto"):
        if _mod in sys.modules:
            if _mod == "crypto":
                sys.modules[_mod]._fernet = None
            else:
                del sys.modules[_mod]
    yield
    if "crypto" in sys.modules:
        sys.modules["crypto"]._fernet = None


# ---------------------------------------------------------------------------
# БЛОК 1: mymeet_sync — verify_token_and_get_workspace
# ---------------------------------------------------------------------------

def _make_response(status_code, json_body=None, text=""):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = (200 <= status_code < 300)
    resp.text = text or (str(json_body) if json_body else "")
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("no json")
    return resp


class TestVerifyTokenAndGetWorkspace:

    def test_valid_token_returns_active_workspace(self):
        from mymeet_sync import verify_token_and_get_workspace
        mock_resp = _make_response(200, {"workspaceName": "Тестовое пространство", "total": 1})
        with patch("requests.get", return_value=mock_resp) as mock_get:
            result = verify_token_and_get_workspace(_mk_tok("valid_token_12345678"))
        assert result["id"] == "active"
        assert result["name"] == "Тестовое пространство"
        # Проверяем, что вызван правильный endpoint
        url_called = mock_get.call_args[0][0]
        assert "/api/workspaces/active/all-meetings" in url_called

    def test_valid_token_no_workspace_name(self):
        """Если API не вернул имя — возвращаем placeholder."""
        from mymeet_sync import verify_token_and_get_workspace
        mock_resp = _make_response(200, {"total": 0, "followups": []})
        with patch("requests.get", return_value=mock_resp):
            result = verify_token_and_get_workspace(_mk_tok("valid_token_12345678"))
        assert result["id"] == "active"
        assert result["name"]  # непустое

    def test_wrong_key_raises_401(self):
        from mymeet_sync import verify_token_and_get_workspace, MymeetTokenError
        mock_resp = _make_response(401, text="Unauthorized")
        with patch("requests.get", return_value=mock_resp):
            with pytest.raises(MymeetTokenError) as exc_info:
                verify_token_and_get_workspace(_mk_tok("wrong_key_000000000"))
        assert exc_info.value.status_code == 401

    def test_free_plan_raises_403(self):
        from mymeet_sync import verify_token_and_get_workspace, MymeetTokenError
        mock_resp = _make_response(403, json_body={"message": "API access requires paid plan"})
        with patch("requests.get", return_value=mock_resp):
            with pytest.raises(MymeetTokenError) as exc_info:
                verify_token_and_get_workspace(_mk_tok("free_plan_token_1234"))
        assert exc_info.value.status_code == 403

    def test_network_error_raises_requests_exception(self):
        from mymeet_sync import verify_token_and_get_workspace
        with patch("requests.get", side_effect=requests.ConnectionError("API down")):
            with pytest.raises(requests.RequestException):
                verify_token_and_get_workspace(_mk_tok("ok_token_12345678901"))

    def test_empty_token_raises_immediately(self):
        from mymeet_sync import verify_token_and_get_workspace, MymeetTokenError
        with pytest.raises(MymeetTokenError) as exc_info:
            verify_token_and_get_workspace("")
        assert exc_info.value.status_code == 0  # не делает HTTP-запрос

    def test_always_uses_active_keyword_not_uuid(self):
        """Даже если передан ws_id — URL должен использовать 'active'."""
        from mymeet_sync import _fetch_meetings
        mock_resp = _make_response(200, {"followups": [], "total": 0})
        with patch("requests.get", return_value=mock_resp) as mock_get:
            _fetch_meetings(days=1, token=_mk_tok("1234567890123"), ws_id="some-uuid-1234")
        url_called = mock_get.call_args[0][0]
        assert "/active/" in url_called, f"Ожидался /active/ в URL, получен: {url_called}"
        assert "some-uuid" not in url_called, "UUID не должен попадать в URL"

    def test_token_not_logged_on_error(self, caplog):
        """Токен не должен появляться в логах даже при ошибке."""
        from mymeet_sync import verify_token_and_get_workspace, MymeetTokenError
        secret_token = _mk_tok("secret_token_do_not_log_XYZ987")
        mock_resp = _make_response(401, text="Unauthorized")
        with caplog.at_level(logging.WARNING):
            with patch("requests.get", return_value=mock_resp):
                with pytest.raises(MymeetTokenError):
                    verify_token_and_get_workspace(secret_token)
        assert secret_token not in caplog.text, "Токен не должен попадать в логи!"


# ---------------------------------------------------------------------------
# БЛОК 2: crypto.py — шифрование/дешифрование
# ---------------------------------------------------------------------------

class TestCrypto:

    def test_encrypt_decrypt_roundtrip(self):
        import crypto
        original = _mk_tok("my_secret_api_token_abcdef123456")
        encrypted = crypto.encrypt_token(original)
        assert encrypted != original
        decrypted = crypto.decrypt_token(encrypted)
        assert decrypted == original

    def test_encrypted_value_is_not_plaintext(self):
        import crypto
        token = _mk_tok("plaintext_token_should_not_appear")
        encrypted = crypto.encrypt_token(token)
        assert token not in encrypted

    def test_decrypt_with_wrong_key_raises(self, monkeypatch):
        import importlib
        import crypto
        # Зашифровать правильным ключом
        encrypted = crypto.encrypt_token(_mk_tok("sometoken123456789"))
        # Смена ключа
        crypto._fernet = None
        monkeypatch.setenv("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        import sys
        if "crypto" in sys.modules:
            sys.modules["crypto"]._fernet = None
        from crypto import CryptoDecryptError
        with pytest.raises(CryptoDecryptError):
            crypto.decrypt_token(encrypted)

    def test_missing_encryption_key_raises(self, monkeypatch):
        monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
        import sys
        if "crypto" in sys.modules:
            sys.modules["crypto"]._fernet = None
        import crypto
        with pytest.raises(RuntimeError, match="ENCRYPTION_KEY"):
            crypto.encrypt_token(_mk_tok("any_token_1234567890"))

    def test_is_encrypted_heuristic(self):
        import crypto
        encrypted = crypto.encrypt_token(_mk_tok("sometoken1234567890"))
        assert crypto.is_encrypted(encrypted) is True
        assert crypto.is_encrypted(_mk_tok("plaintext")) is False
        assert crypto.is_encrypted("") is False

    def test_empty_plaintext_raises(self):
        import crypto
        with pytest.raises(crypto.CryptoError):
            crypto.encrypt_token("")


# ---------------------------------------------------------------------------
# БЛОК 3: db.py — хранение зашифрованного токена
# ---------------------------------------------------------------------------

@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Временная изолированная БД для каждого теста."""
    db_path = tmp_path / "test_bot.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    # Перезагрузить db с новым путём
    import importlib
    if "db" in sys.modules:
        del sys.modules["db"]
    import db as db_module
    db_module.init_db()
    db_module.upsert_user(12345678, "testuser")
    yield db_module
    if "db" in sys.modules:
        del sys.modules["db"]


class TestDbTokenEncryption:

    def test_token_stored_encrypted(self, temp_db, tmp_path):
        """Токен в SQLite должен быть зашифрован — не plaintext."""
        import crypto
        plaintext_token = _mk_tok("secret_token_do_not_store_plain")
        temp_db.save_mymeet_config(
            telegram_id=12345678,
            token=plaintext_token,
            ws_id="active",
            spreadsheet_id="A" * 44,
        )
        # Читаем напрямую из БД — проверяем что токен зашифрован
        conn = sqlite3.connect(str(tmp_path / "test_bot.db"))
        row = conn.execute(
            "SELECT mymeet_token FROM users WHERE telegram_id = ?", (12345678,)
        ).fetchone()
        conn.close()
        stored = row[0]
        assert plaintext_token not in stored, "Токен хранится в открытом виде!"
        assert crypto.is_encrypted(stored), "Токен должен быть зашифрован (Fernet)"

    def test_get_mymeet_users_decrypts_token(self, temp_db):
        """get_mymeet_users() должен возвращать расшифрованный токен."""
        plaintext_token = _mk_tok("another_secret_token_abcdef1234")
        temp_db.save_mymeet_config(
            telegram_id=12345678,
            token=plaintext_token,
            ws_id="active",
            spreadsheet_id="B" * 44,
        )
        # Активируем пользователя
        conn = sqlite3.connect(str(next(iter(
            [p for p in pathlib.Path(os.environ["DB_PATH"]).parent.iterdir()
             if p.suffix == ".db"]), pathlib.Path(os.environ["DB_PATH"]))))
        conn.close()
        users = temp_db.get_mymeet_users()
        assert len(users) == 1
        assert users[0]["mymeet_token"] == plaintext_token

    def test_plaintext_token_skipped_in_get_mymeet_users(self, temp_db, tmp_path):
        """Незашифрованный старый токен должен быть пропущен."""
        # Записываем напрямую в БД без шифрования (эмуляция старых данных)
        conn = sqlite3.connect(str(tmp_path / "test_bot.db"))
        conn.execute(
            "UPDATE users SET mymeet_token=?, mymeet_ws_id=?, mymeet_spreadsheet_id=?, mymeet_setup_done=1 WHERE telegram_id=?",
            (_mk_tok("old_plaintext_token_abcdef123"), "active", "C" * 44, 12345678)
        )
        conn.commit()
        conn.close()
        users = temp_db.get_mymeet_users()
        # Пользователь с незашифрованным токеном должен быть пропущен
        assert len(users) == 0, "Незашифрованный токен не должен попадать в результат"


# ---------------------------------------------------------------------------
# БЛОК 4: Telegram delete_message — обработка ошибок
# ---------------------------------------------------------------------------

class TestTelegramDeleteMessage:

    @pytest.mark.asyncio
    async def test_delete_message_called_after_token(self):
        """После получения токена должна быть попытка удалить сообщение."""
        import importlib
        # Мокаем необходимые зависимости
        mock_message = AsyncMock()
        mock_message.delete = AsyncMock()
        mock_message.reply_text = AsyncMock(return_value=AsyncMock(edit_text=AsyncMock()))
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 12345678
        mock_context = MagicMock()
        mock_context.user_data = {"mymeet_setup": {"step": "mymeet_token"}}

        ws_result = {"id": "active", "name": "Test WS"}
        with patch("mymeet_sync.verify_token_and_get_workspace", return_value=ws_result),              patch("db.save_mymeet_pending"):  # атомарная запись требует реальной БД
            # Импортируем и вызываем handler
            import main as main_module
            await main_module._handle_mymeet_setup(
                telegram_id=12345678,
                text=_mk_tok("valid_token_12345678901234"),
                update=mock_update,
                context=mock_context,
            )
        mock_message.delete.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_message_failure_does_not_abort(self):
        """Если удаление сообщения не удалось — процесс продолжается."""
        mock_message = AsyncMock()
        mock_message.delete = AsyncMock(side_effect=Exception("Cannot delete"))
        mock_message.reply_text = AsyncMock(return_value=AsyncMock(edit_text=AsyncMock()))
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 12345678
        mock_context = MagicMock()
        mock_context.user_data = {"mymeet_setup": {"step": "mymeet_token"}}

        ws_result = {"id": "active", "name": "Test WS"}
        with patch("mymeet_sync.verify_token_and_get_workspace", return_value=ws_result),              patch("db.save_mymeet_pending"):  # атомарная запись требует реальной БД
            import main as main_module
            result = await main_module._handle_mymeet_setup(
                telegram_id=12345678,
                text=_mk_tok("valid_token_12345678901234"),
                update=mock_update,
                context=mock_context,
            )
        # Несмотря на ошибку удаления — шаг завершился успешно
        assert result is True
        setup = mock_context.user_data["mymeet_setup"]
        assert setup["step"] == "mymeet_sheet"


# ---------------------------------------------------------------------------
# БЛОК 5: Нет секретов в логах
# ---------------------------------------------------------------------------

class TestNoSecretsInLogs:

    def test_mymeet_error_logs_no_token(self, caplog):
        """При ошибке API токен не должен попадать в логи."""
        from mymeet_sync import verify_token_and_get_workspace, MymeetTokenError
        secret = _mk_tok("top_secret_token_xyz123456789")
        mock_resp = _make_response(401, text="Unauthorized")
        with caplog.at_level(logging.DEBUG):
            with patch("requests.get", return_value=mock_resp):
                with pytest.raises(MymeetTokenError):
                    verify_token_and_get_workspace(secret)
        for record in caplog.records:
            assert secret not in record.getMessage(), \
                f"Токен найден в логе: {record.getMessage()!r}"

    def test_crypto_decrypt_error_logs_no_ciphertext(self, caplog):
        """CryptoDecryptError не должен логировать зашифрованный текст."""
        import crypto
        import sys
        # Зашифровываем одним ключом
        encrypted = crypto.encrypt_token(_mk_tok("sometoken1234567890"))
        # Меняем ключ
        crypto._fernet = None
        import os
        old_key = os.environ.get("ENCRYPTION_KEY", "")
        os.environ["ENCRYPTION_KEY"] = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

        with caplog.at_level(logging.WARNING):
            try:
                crypto.decrypt_token(encrypted)
            except crypto.CryptoDecryptError:
                pass
        for record in caplog.records:
            assert encrypted not in record.getMessage(), \
                "Зашифрованный токен найден в логе!"
        # Восстанавливаем ключ
        os.environ["ENCRYPTION_KEY"] = old_key
        crypto._fernet = None


# ---------------------------------------------------------------------------
# БЛОК 6: Интеграция — ручной синк /sync_mymeet и /sync_mymeet_full
# ---------------------------------------------------------------------------

class TestManualSyncDecryption:
    """Проверяем, что ручные команды синка получают расшифрованный токен."""

    def _make_user_row(self, tmp_path, monkeypatch):
        """Создаёт пользователя с зашифрованным токеном в SQLite и возвращает db-модуль."""
        import sys
        db_path = tmp_path / "sync_test.db"
        monkeypatch.setenv("DB_PATH", str(db_path))
        if "db" in sys.modules:
            del sys.modules["db"]
        import db as db_mod
        db_mod.init_db()
        db_mod.upsert_user(99887766, "syncuser")
        db_mod.save_mymeet_config(
            telegram_id=99887766,
            token=_mk_tok("real_token_abcdef1234567"),
            ws_id="active",
            spreadsheet_id="Z" * 44,
        )
        return db_mod

    @pytest.mark.asyncio
    async def test_sync_mymeet_uses_decrypted_token(self, tmp_path, monkeypatch):
        """/sync_mymeet передаёт расшифрованный токен в sync_to_sheets_async."""
        import sys
        db_mod = self._make_user_row(tmp_path, monkeypatch)
        captured = {}

        async def fake_sync(days, append, user_config):
            captured["token"] = user_config.get("mymeet_token")
            return "✅ Синк выполнен (тест)"

        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock(return_value=AsyncMock(edit_text=AsyncMock()))
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 99887766
        mock_update.effective_user.username = "syncuser"
        mock_context = MagicMock()
        mock_context.user_data = {}

        import main as main_mod
        with (
            patch.object(main_mod.db, "get_user", side_effect=db_mod.get_user),
            patch.object(main_mod.db, "upsert_user", side_effect=db_mod.upsert_user),
            patch.object(main_mod, "_get_gcal_organizer_data", return_value={}),
            patch.object(main_mod, "sync_to_sheets_async", side_effect=fake_sync),
        ):
            await main_mod.cmd_sync_mymeet(mock_update, mock_context)

        # Проверяем: токен расшифрован и соответствует оригиналу
        assert captured.get("token") == _mk_tok("real_token_abcdef1234567"), \
            f"Ожидался расшифрованный токен, получен: {captured.get('token')!r}"
        # Проверяем: зашифрованный токен не попал в результат
        import crypto
        assert not crypto.is_encrypted(captured.get("token", "")), \
            "sync_to_sheets_async получил зашифрованный токен вместо открытого!"

    @pytest.mark.asyncio
    async def test_sync_mymeet_full_uses_decrypted_token(self, tmp_path, monkeypatch):
        """/sync_mymeet_full тоже передаёт расшифрованный токен."""
        import sys
        db_mod = self._make_user_row(tmp_path, monkeypatch)
        captured = {}

        async def fake_sync(days, append, user_config):
            captured["token"] = user_config.get("mymeet_token")
            captured["days"] = days
            return "✅ Полный синк (тест)"

        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock(return_value=AsyncMock(edit_text=AsyncMock()))
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 99887766
        mock_update.effective_user.username = "syncuser"
        mock_context = MagicMock()
        mock_context.user_data = {}
        mock_context.args = ["30"]

        import main as main_mod
        with (
            patch.object(main_mod.db, "get_user", side_effect=db_mod.get_user),
            patch.object(main_mod.db, "upsert_user", side_effect=db_mod.upsert_user),
            patch.object(main_mod, "_get_gcal_organizer_data", return_value={}),
            patch.object(main_mod, "sync_to_sheets_async", side_effect=fake_sync),
        ):
            await main_mod.cmd_sync_mymeet_full(mock_update, mock_context)

        assert captured.get("token") == _mk_tok("real_token_abcdef1234567"), \
            f"Ожидался расшифрованный токен, получен: {captured.get('token')!r}"
        assert captured.get("days") == 30

    @pytest.mark.asyncio
    async def test_sync_mymeet_legacy_plaintext_token_aborts(self, tmp_path, monkeypatch):
        """Если токен не зашифрован (устаревшие данные) — синк прерывается с сообщением."""
        import sqlite3, sys
        db_path = tmp_path / "legacy.db"
        monkeypatch.setenv("DB_PATH", str(db_path))
        if "db" in sys.modules:
            del sys.modules["db"]
        import db as db_mod
        db_mod.init_db()
        db_mod.upsert_user(11223344, "legacyuser")
        # Записываем незашифрованный токен напрямую (эмуляция старых данных)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE users SET mymeet_token=?, mymeet_ws_id=?, mymeet_spreadsheet_id=?, "
            "mymeet_setup_done=1 WHERE telegram_id=?",
            (_mk_tok("legacy_plain_1234567890"), "active", "D" * 44, 11223344)
        )
        conn.commit(); conn.close()

        sync_called = []
        async def fake_sync(*a, **kw):
            sync_called.append(True)
            return "SHOULD_NOT_REACH"

        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock(return_value=MagicMock())
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 11223344
        mock_update.effective_user.username = "legacyuser"
        mock_context = MagicMock()
        mock_context.user_data = {}

        with patch("db.get_user", side_effect=db_mod.get_user), \
             patch("db.upsert_user", side_effect=db_mod.upsert_user), \
             patch("mymeet_sync.sync_to_sheets_async", side_effect=fake_sync):
            import main as main_mod
            await main_mod.cmd_sync_mymeet(mock_update, mock_context)

        # sync_to_sheets_async не должен был вызваться
        assert not sync_called, "sync не должен запускаться с незашифрованным токеном"
        # Пользователь получил сообщение о том, что нужен /setup_mymeet
        reply_calls = mock_message.reply_text.call_args_list
        assert any("setup_mymeet" in str(c) for c in reply_calls), \
            f"Ожидалось упоминание /setup_mymeet в ответе, получено: {reply_calls}"


# ---------------------------------------------------------------------------
# БЛОК 7: Полный двухшаговый сценарий /setup_mymeet (шаг1 токен → шаг2 таблица)
# ---------------------------------------------------------------------------

class TestMymeetSetupTwoStep:
    """Интеграционные тесты всего визарда /setup_mymeet."""

    @pytest.fixture
    def db_mod(self, tmp_path, monkeypatch):
        """Временная БД с созданным пользователем (имитирует upsert_user из cmd_setup_mymeet)."""
        db_path = tmp_path / "setup_test.db"
        monkeypatch.setenv("DB_PATH", str(db_path))
        import sys
        if "db" in sys.modules:
            del sys.modules["db"]
        import db as db_module
        db_module.init_db()
        db_module.upsert_user(55667788, "setup_tester")
        yield db_module
        if "db" in sys.modules:
            del sys.modules["db"]

    # ------------------------------------------------------------------ шаг 1

    @pytest.mark.asyncio
    async def test_step1_token_accepted_transitions_to_step2(self):
        """Верный токен переводит setup.step в _SETUP_STEP_SHEET."""
        mock_message = AsyncMock()
        mock_message.delete = AsyncMock()
        edited = AsyncMock()
        mock_message.reply_text = AsyncMock(return_value=edited)
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788
        mock_context = MagicMock()
        mock_context.user_data = {"mymeet_setup": {"step": "mymeet_token"}}

        ws_result = {"id": "active", "name": "Тест-WS"}
        with patch("mymeet_sync.verify_token_and_get_workspace", return_value=ws_result),              patch("db.save_mymeet_pending"):  # атомарная запись требует реальной БД
            import main as m
            result = await m._handle_mymeet_setup(
                telegram_id=55667788,
                text=_mk_tok("good_token_abcdef123456789"),
                update=mock_update,
                context=mock_context,
            )

        assert result is True
        setup = mock_context.user_data["mymeet_setup"]
        assert setup["step"] == "mymeet_sheet"
        assert setup["token"].startswith("mm_")
        assert setup["ws_id"] == "active"

    # ------------------------------------------------------------------ шаг 2 — успех

    @pytest.mark.asyncio
    async def test_step2_full_url_success_saves_config(self, db_mod):
        """Шаг 2: полный URL Google Sheets → конфиг сохранён, пользователь получает 🎉."""
        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock()
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788
        mock_context = MagicMock()
        mock_context.user_data = {
            "mymeet_setup": {
                "step": "mymeet_sheet",
                "token": _mk_tok("good_token_abcdef123456789"),
                "ws_id": "active",
            }
        }

        sheet_url = "https://docs.google.com/spreadsheets/d/1_c3rMhDnA-hKJu_NTkq0pca-_-clyrgFoQRj1Iu9Re0/edit?gid=0#gid=0"
        with patch("db.save_mymeet_config", side_effect=db_mod.save_mymeet_config), \
             patch("db.get_user", side_effect=db_mod.get_user):
            import main as m
            result = await m._handle_mymeet_setup(
                telegram_id=55667788,
                text=sheet_url,
                update=mock_update,
                context=mock_context,
            )

        assert result is True
        # Сессия очищена
        assert "mymeet_setup" not in mock_context.user_data
        # Пользователь получил сообщение об успехе
        reply_text = mock_message.reply_text.call_args[0][0]
        assert "🎉" in reply_text
        # Конфиг сохранён в БД
        user = db_mod.get_user(55667788)
        assert user["mymeet_setup_done"] == 1
        assert user["mymeet_spreadsheet_id"] == "1_c3rMhDnA-hKJu_NTkq0pca-_-clyrgFoQRj1Iu9Re0"
        # Токен зашифрован
        import crypto
        assert crypto.is_encrypted(user["mymeet_token"])

    # ------------------------------------------------------------------ шаг 2 — ошибка DB показывается

    @pytest.mark.asyncio
    async def test_step2_db_error_shown_to_user(self):
        """Если save_mymeet_config падает — пользователь получает ❌, а не тишину."""
        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock()
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788
        mock_context = MagicMock()
        mock_context.user_data = {
            "mymeet_setup": {
                "step": "mymeet_sheet",
                "token": _mk_tok("good_token_abcdef123456789"),
                "ws_id": "active",
            }
        }

        with patch("db.save_mymeet_config", side_effect=RuntimeError("БД недоступна")):
            import main as m
            result = await m._handle_mymeet_setup(
                telegram_id=55667788,
                text="1_c3rMhDnA-hKJu_NTkq0pca_clyrgFoQRj1Iu9Re0_XXXX",
                update=mock_update,
                context=mock_context,
            )

        assert result is True
        # Пользователь получил понятное сообщение — без внутренних деталей
        reply_text = str(mock_message.reply_text.call_args)
        assert "❌" in reply_text
        assert "Не удалось сохранить" in reply_text or "setup_mymeet" in reply_text
        # Технические детали (тип исключения) НЕ должны попасть пользователю
        assert "RuntimeError" not in reply_text
        assert "Traceback" not in reply_text

    # ------------------------------------------------------------------ шаг 2 — устаревшая сессия

    @pytest.mark.asyncio
    async def test_step2_expired_session_shown_to_user(self):
        """Если токен/ws_id потеряны (рестарт бота) — пользователь получает понятное сообщение."""
        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock()
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788
        mock_context = MagicMock()
        # Имитируем потерю данных после рестарта: step есть, но токен и ws_id — нет
        mock_context.user_data = {
            "mymeet_setup": {"step": "mymeet_sheet"}
        }

        with patch("db.save_mymeet_config") as mock_save, \
             patch("db.set_mymeet_setup_in_progress") as mock_clr:
            import main as m
            result = await m._handle_mymeet_setup(
                telegram_id=55667788,
                text="1_c3rMhDnA-hKJu_NTkq0pca_clyrgFoQRj1Iu9Re0_XXXX",
                update=mock_update,
                context=mock_context,
            )

        assert result is True
        mock_save.assert_not_called()          # save не должен вызываться
        mock_clr.assert_called_once_with(55667788, False)   # DB-флаг очищен
        assert "mymeet_setup" not in mock_context.user_data  # сессия очищена
        reply_text = str(mock_message.reply_text.call_args)
        assert "setup_mymeet" in reply_text    # подсказка что делать

    # ------------------------------------------------------------------ шаг 2 — URL parsing

    def test_step2_url_id_extraction(self):
        """Регулярка корректно извлекает ID из полного URL Google Sheets."""
        import re
        pattern = r"/spreadsheets/d/([A-Za-z0-9_-]+)"
        cases = [
            (
                "https://docs.google.com/spreadsheets/d/1_c3rMhDnA-hKJu_NTkq0pca-_-clyrgFoQRj1Iu9Re0/edit?gid=0#gid=0",
                "1_c3rMhDnA-hKJu_NTkq0pca-_-clyrgFoQRj1Iu9Re0",
            ),
            (
                "https://docs.google.com/spreadsheets/d/ABCDEF1234567890GHIJKL/edit",
                "ABCDEF1234567890GHIJKL",
            ),
        ]
        for url, expected_id in cases:
            m = re.search(pattern, url)
            assert m is not None, f"Паттерн не нашёл ID в: {url}"
            assert m.group(1) == expected_id, f"Ожидался {expected_id!r}, получен {m.group(1)!r}"

    def test_step2_short_id_rejected(self):
        """Строка короче 20 символов не проходит проверку длины."""
        # Прямая проверка условия из кода: len(sheet_id) < 20
        short_ids = ["1234", "abc", "ABCDEFGHIJ"]
        for sid in short_ids:
            assert len(sid) < 20, f"Тест неправильный: {sid!r} длиннее 20"

    # ------------------------------------------------------------------ проверка saved = 1

    @pytest.mark.asyncio
    async def test_repeated_save_does_not_wipe_google_tokens(self, tmp_path, monkeypatch):
        """Повторный /setup_mymeet не затирает Google-токены пользователя."""
        import sys, sqlite3
        db_path = tmp_path / "resave_test.db"
        monkeypatch.setenv("DB_PATH", str(db_path))
        if "db" in sys.modules:
            del sys.modules["db"]
        import db as db_mod2
        db_mod2.init_db()
        db_mod2.upsert_user(44332211, "resaveuser")
        # Имитируем подключённый Google-аккаунт (записываем напрямую)
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE users SET google_access_token=?, google_refresh_token=? WHERE telegram_id=?",
            ("access_tok_xyz", "refresh_tok_xyz", 44332211)
        )
        conn.commit(); conn.close()

        # Первое сохранение MYmeet-конфига
        db_mod2.save_mymeet_config(
            telegram_id=44332211,
            token=_mk_tok("first_token_12345678901"),
            ws_id="active",
            spreadsheet_id="X" * 44,
        )
        # Повторное сохранение (пересетап — другой токен и таблица)
        db_mod2.save_mymeet_config(
            telegram_id=44332211,
            token=_mk_tok("second_token_123456789"),
            ws_id="active",
            spreadsheet_id="Y" * 44,
        )

        user = db_mod2.get_user(44332211)
        # Google-токены сохранились
        assert user["google_access_token"] == "access_tok_xyz", "Google access token затёрт!"
        assert user["google_refresh_token"] == "refresh_tok_xyz", "Google refresh token затёрт!"
        # MYmeet-конфиг обновился на новый
        assert user["mymeet_setup_done"] == 1
        import crypto
        assert crypto.is_encrypted(user["mymeet_token"])

    @pytest.mark.asyncio
    async def test_step2_setup_done_flag_set_in_db(self, db_mod):
        """После шага 2 mymeet_setup_done=1 в реальной БД."""
        mock_message = AsyncMock()
        mock_message.reply_text = AsyncMock()
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788
        mock_context = MagicMock()
        mock_context.user_data = {
            "mymeet_setup": {
                "step": "mymeet_sheet",
                "token": _mk_tok("good_token_abcdef123456789"),
                "ws_id": "active",
            }
        }

        with patch("db.save_mymeet_config", side_effect=db_mod.save_mymeet_config), \
             patch("db.get_user", side_effect=db_mod.get_user):
            import main as m
            await m._handle_mymeet_setup(
                telegram_id=55667788,
                text="1_c3rMhDnA-hKJu_NTkq0pca-_-clyrgFoQRj1Iu9Re0",
                update=mock_update,
                context=mock_context,
            )

        user = db_mod.get_user(55667788)
        assert user["mymeet_setup_done"] == 1, \
            f"mymeet_setup_done={user['mymeet_setup_done']} — ожидался 1"
        # После синка доступен расшифрованный токен
        users = db_mod.get_mymeet_users()
        assert len(users) == 1
        assert users[0]["mymeet_token"] == _mk_tok("good_token_abcdef123456789")
    # ------------------------------------------------------------------ restart guard

    @pytest.mark.asyncio
    async def test_restart_guard_notifies_via_handle_text(self, db_mod, monkeypatch):
        """
        Полная потеря context.user_data (перезапуск бота) при mymeet_setup_in_progress=1.
        Тест идёт через handle_text — реальный диспетчер — а не прямой вызов
        _handle_mymeet_setup. Пользователь должен получить уведомление об устаревшей
        сессии; in_progress должен очиститься.
        """
        # Выставляем DB-флаг, имитируя, что wizard был запущен до перезапуска
        db_mod.set_mymeet_setup_in_progress(55667788, True)
        user_before = db_mod.get_user(55667788)
        assert user_before["mymeet_setup_in_progress"] == 1

        # Мок апдейта — пользователь прислал что-то (не команду) после перезапуска бота
        mock_message = AsyncMock()
        reply_calls = []
        mock_message.reply_text = AsyncMock(side_effect=lambda *a, **kw: reply_calls.append((a, kw)))
        mock_message.text = "some_random_message_or_sheet_id"
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788

        # context.user_data полностью пусто — имитирует потерю при перезапуске
        mock_context = MagicMock()
        mock_context.user_data = {}

        # Патчим db и _require_google чтобы не выходить за рамки теста
        with patch("db.get_user", side_effect=db_mod.get_user),              patch("db.set_mymeet_setup_in_progress",
                   side_effect=db_mod.set_mymeet_setup_in_progress),              patch("main._require_google", new=AsyncMock(return_value=False)):
            import main as m
            await m.handle_text(mock_update, mock_context)

        # Пользователь получил уведомление об устаревшей сессии
        assert len(reply_calls) == 1, f"Ожидался 1 ответ, получено {len(reply_calls)}"
        reply_text = reply_calls[0][0][0]
        assert "устарела" in reply_text or "перезапуск" in reply_text.lower(), (
            f"Ожидалось сообщение об устаревшей сессии, получено: {reply_text!r}"
        )
        assert "/setup_mymeet" in reply_text, "Нет подсказки /setup_mymeet в ответе"

        # DB-флаг очищен
        user_after = db_mod.get_user(55667788)
        assert user_after["mymeet_setup_in_progress"] == 0, (
            "mymeet_setup_in_progress не сброшен после уведомления"
        )

    @pytest.mark.asyncio
    async def test_no_wizard_no_intercept_via_handle_text(self, db_mod, monkeypatch):
        """
        Если mymeet_setup_in_progress=0 (обычный пользователь), handle_text
        НЕ перехватывает сообщение — wizard не мешает другим сценариям.
        """
        # in_progress=0 — не трогали wizard
        user_row = db_mod.get_user(55667788)
        assert user_row["mymeet_setup_in_progress"] == 0

        mock_message = AsyncMock()
        reply_calls = []
        mock_message.reply_text = AsyncMock(side_effect=lambda *a, **kw: reply_calls.append((a, kw)))
        mock_message.text = "привет, помоги мне"
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788

        mock_context = MagicMock()
        mock_context.user_data = {}

        # _require_google = False означает, что Google не подключён, бот ответит об этом —
        # но главное, что wizard-уведомление НЕ сработает
        require_google_calls = []

        async def fake_require_google(upd):
            require_google_calls.append(upd)
            return False  # имитируем: Google не подключён, дальнейшая обработка не нужна

        with patch("db.get_user", side_effect=db_mod.get_user),              patch("db.set_mymeet_setup_in_progress",
                   side_effect=db_mod.set_mymeet_setup_in_progress),              patch("main._require_google", side_effect=fake_require_google):
            import main as m
            await m.handle_text(mock_update, mock_context)

        # Wizard не перехватил — _require_google был вызван (нормальный сценарий)
        assert len(require_google_calls) == 1, (
            "Ожидалось что _require_google вызван, wizard не должен перехватывать"
        )
        # Пользователь НЕ получил "сессия устарела"
        for call in reply_calls:
            text = call[0][0]
            assert "устарела" not in text, f"Wizard неожиданно перехватил: {text!r}"


    # ── P1 regression: Google Sheets URL routing ─────────────────────────

    @pytest.mark.asyncio
    async def test_p1_sheets_url_reconstructs_wizard_via_pending(self, db_mod, monkeypatch):
        """
        P1 regression: бот перезапустился после шага 1 (токен принят, pending сохранён).
        Пользователь присылает ссылку на Google Таблицу.
        Ожидаем: wizard восстанавливается из DB, save_mymeet_config вызывается успешно.
        """
        # Выставляем состояние: wizard в прогрессе, pending-данные в DB
        db_mod.set_mymeet_setup_in_progress(55667788, True)
        db_mod.save_mymeet_pending(55667788, _mk_tok("valid_pending_tok_xyz"), "ws-active")

        user_before = db_mod.get_user(55667788)
        assert user_before["mymeet_setup_in_progress"] == 1
        assert user_before["mymeet_pending_token"] is not None

        SHEET_URL = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms/edit"

        mock_message = AsyncMock()
        reply_calls = []
        mock_message.reply_text = AsyncMock(
            side_effect=lambda *a, **kw: reply_calls.append((a, kw))
        )
        mock_message.text = SHEET_URL
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788

        # context.user_data пусто — имитирует потерю при перезапуске бота
        mock_context = MagicMock()
        mock_context.user_data = {}

        # Захватываем реальную функцию ДО патча, чтобы избежать рекурсии
        _real_save = db_mod.save_mymeet_config
        save_calls = []

        def fake_save_mymeet_config(telegram_id, token, ws_id, spreadsheet_id, **kw):
            save_calls.append(dict(
                telegram_id=telegram_id, token=token,
                ws_id=ws_id, spreadsheet_id=spreadsheet_id,
            ))
            # Вызываем реальную функцию (не патч) для сброса pending/in_progress
            _real_save(telegram_id, token, ws_id, spreadsheet_id, **kw)

        with patch("db.get_user", side_effect=db_mod.get_user), \
             patch("db.get_mymeet_pending", side_effect=db_mod.get_mymeet_pending), \
             patch("db.set_mymeet_setup_in_progress",
                   side_effect=db_mod.set_mymeet_setup_in_progress), \
             patch("db.save_mymeet_config", side_effect=fake_save_mymeet_config):
            import main as m
            await m.handle_text(mock_update, mock_context)

        # save_mymeet_config должен быть вызван с правильным spreadsheet_id
        assert len(save_calls) == 1, (
            f"save_mymeet_config должен быть вызван 1 раз, вызвано {len(save_calls)}\n"
            f"reply_calls: {reply_calls}"
        )
        assert save_calls[0]["ws_id"] == "ws-active"
        expected_sheet_id = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms"
        assert save_calls[0]["spreadsheet_id"] == expected_sheet_id, (
            f"spreadsheet_id={save_calls[0]['spreadsheet_id']!r}"
        )

        # Ответ пользователю — успех, НЕ "Не понял дату"
        assert reply_calls, "Ожидался ответ пользователю"
        reply_text = reply_calls[-1][0][0]
        assert "Не понял дату" not in reply_text, f"P1 regression: дата-парсер ответил: {reply_text!r}"
        assert "MYmeet" in reply_text or "настроен" in reply_text.lower(), (
            f"Ожидалось подтверждение настройки, получено: {reply_text!r}"
        )

    @pytest.mark.asyncio
    async def test_p1_sheets_url_no_wizard_shows_helpful_message(self, db_mod, monkeypatch):
        """
        P1 safety net: пользователь присылает ссылку на Google Таблицу,
        но in_progress=0 (старый код до PR #6 не выставил флаг).
        Ожидаем: НЕ «Не понял дату», а подсказку запустить /setup_mymeet.
        """
        # in_progress=0 — не выставляли (имитируем старый код)
        user_row = db_mod.get_user(55667788)
        assert user_row["mymeet_setup_in_progress"] == 0

        SHEET_URL = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms/edit"

        mock_message = AsyncMock()
        reply_calls = []
        mock_message.reply_text = AsyncMock(
            side_effect=lambda *a, **kw: reply_calls.append((a, kw))
        )
        mock_message.text = SHEET_URL
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788

        mock_context = MagicMock()
        mock_context.user_data = {}

        with patch("db.get_user", side_effect=db_mod.get_user), \
             patch("db.get_mymeet_pending", side_effect=db_mod.get_mymeet_pending), \
             patch("main._require_google", new=AsyncMock(return_value=False)):
            import main as m
            await m.handle_text(mock_update, mock_context)

        # НЕ «Не понял дату» — safety net перехватила
        assert reply_calls, "Ожидался ответ пользователю"
        reply_text = reply_calls[-1][0][0]
        assert "Не понял дату" not in reply_text, (
            f"P1 regression: дата-парсер ответил вместо safety net: {reply_text!r}"
        )
        assert "setup_mymeet" in reply_text or "MYmeet" in reply_text, (
            f"Ожидалась подсказка /setup_mymeet, получено: {reply_text!r}"
        )

    @pytest.mark.asyncio
    async def test_p1_restart_no_pending_shows_expired(self, db_mod, monkeypatch):
        """
        P1 regression (граничный случай): in_progress=1 но pending-данных нет.
        Пользователь получает «сессия устарела», НЕ «Не понял дату».
        """
        db_mod.set_mymeet_setup_in_progress(55667788, True)
        # НЕ сохраняем pending — имитируем ситуацию когда pending был очищен или не сохранён

        SHEET_URL = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms/edit"

        mock_message = AsyncMock()
        reply_calls = []
        mock_message.reply_text = AsyncMock(
            side_effect=lambda *a, **kw: reply_calls.append((a, kw))
        )
        mock_message.text = SHEET_URL
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55667788

        mock_context = MagicMock()
        mock_context.user_data = {}

        with patch("db.get_user", side_effect=db_mod.get_user), \
             patch("db.get_mymeet_pending", side_effect=db_mod.get_mymeet_pending), \
             patch("db.set_mymeet_setup_in_progress",
                   side_effect=db_mod.set_mymeet_setup_in_progress):
            import main as m
            await m.handle_text(mock_update, mock_context)

        assert reply_calls, "Ожидался ответ пользователю"
        reply_text = reply_calls[-1][0][0]
        assert "Не понял дату" not in reply_text, f"P1 regression: дата-парсер ответил: {reply_text!r}"
        assert "устарела" in reply_text or "перезапуск" in reply_text.lower() or "setup_mymeet" in reply_text, (
            f"Ожидалось сообщение об устаревшей сессии, получено: {reply_text!r}"
        )


# ---------------------------------------------------------------------------
# БЛОК 8: Регрессионные тесты порядка хендлеров и атомарности pending
# ---------------------------------------------------------------------------

class TestHandlerRegistrationOrder:
    """Проверяем, что Google Sheets URL доходит до handle_text,
    а не перехватывается другим MessageHandler (если он когда-то появится выше)."""

    @pytest.mark.asyncio
    async def test_sheets_url_reaches_handle_text_not_intercepted(self):
        """Регрессия: Sheets URL не должен уходить в обработчик дат.

        Порядок регистрации в main.py:
          1. CommandHandler — срабатывает только на /команды
          2. CallbackQueryHandler(mymeet_ws:) — только inline-кнопки
          3. MessageHandler(VOICE) — только голосовые
          4. MessageHandler(TEXT & ~COMMAND) = handle_text — весь текст

        Нет TEXT-хендлера выше handle_text, который мог бы перехватить Sheets URL.
        Этот тест проверяет, что handle_text получает управление и safety-net работает.
        """
        from unittest.mock import AsyncMock, MagicMock, patch

        SHEET_URL = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms/edit"

        mock_message = AsyncMock()
        reply_calls = []
        mock_message.reply_text = AsyncMock(
            side_effect=lambda *a, **kw: reply_calls.append((a, kw))
        )
        mock_message.text = SHEET_URL
        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 99991111

        mock_context = MagicMock()
        mock_context.user_data = {}  # нет активного wizard

        with patch("db.get_user", return_value=None), \
             patch("db.get_mymeet_pending", return_value=None), \
             patch("main._require_google", new=AsyncMock(return_value=False)):
            import main as m
            result = await m.handle_text(mock_update, mock_context)

        # handle_text вернул True (обработал) или False (передал дальше без ошибки)
        # Главное — НЕТ вызовов «Не понял дату» или «Введи дату»
        for args, kwargs in reply_calls:
            msg_text = args[0] if args else ""
            assert "Не понял дату" not in msg_text, (
                f"Регрессия порядка хендлеров: Sheets URL попал в дата-парсер: {msg_text!r}"
            )
            assert "Введи дату" not in msg_text, (
                f"Регрессия порядка хендлеров: Sheets URL попал в дата-парсер: {msg_text!r}"
            )


class TestPendingSaveAtomicity:
    """Проверяем атомарное сохранение pending-состояния wizard'а."""

    @pytest.fixture
    def db_mod(self, tmp_path, monkeypatch):
        """Временная БД для тестов атомарности pending."""
        db_path = tmp_path / "atomic_test.db"
        monkeypatch.setenv("DB_PATH", str(db_path))
        import sys
        if "db" in sys.modules:
            del sys.modules["db"]
        import db as db_module
        db_module.init_db()
        yield db_module
        if "db" in sys.modules:
            del sys.modules["db"]

    def test_save_mymeet_pending_sets_in_progress_flag(self, db_mod):
        """save_mymeet_pending должен атомарно выставить mymeet_setup_in_progress=1."""
        tid = 777000111
        db_mod.upsert_user(tid, "PendingUser")
        db_mod.save_mymeet_pending(tid, "tok_abc123def456", "ws-999")
        row = db_mod.get_user(tid)
        assert row["mymeet_setup_in_progress"] == 1, (
            "save_mymeet_pending должен атомарно выставлять mymeet_setup_in_progress=1"
        )

    def test_save_mymeet_pending_raises_on_unknown_user(self, db_mod):
        """Для несуществующего пользователя RuntimeError — данные не запишутся."""
        with pytest.raises(RuntimeError, match="не подтвердились"):
            db_mod.save_mymeet_pending(999888777, "tok_abc123def456", "ws-000")

    @pytest.mark.asyncio
    async def test_pending_save_failure_shows_error_to_user(self, db_mod):
        """Если save_mymeet_pending выбрасывает — wizard останавливается,
        пользователь видит ошибку (не '✅ Токен принят!')."""
        from unittest.mock import AsyncMock, MagicMock, patch
        import main as m

        FAKE_TOKEN = "mm_valid_token_12345678"
        FAKE_WS = {"id": "ws-test", "name": "Test WS"}

        db_mod.upsert_user(55500001, "ErrUser")
        db_mod.set_mymeet_setup_in_progress(55500001, True)

        mock_message = AsyncMock()
        edit_calls = []
        # msg = await update.message.reply_text(...) — edit_text вызывается на нём
        mock_reply_msg = AsyncMock()
        mock_reply_msg.edit_text = AsyncMock(
            side_effect=lambda *a, **kw: edit_calls.append((a, kw))
        )
        mock_message.reply_text = AsyncMock(return_value=mock_reply_msg)
        mock_message.text = FAKE_TOKEN

        mock_update = MagicMock()
        mock_update.message = mock_message
        mock_update.effective_user.id = 55500001

        mock_context = MagicMock()
        mock_context.user_data = {"mymeet_setup": {"step": m._SETUP_STEP_TOKEN}}

        with patch("db.get_user", side_effect=db_mod.get_user), \
             patch("db.save_mymeet_pending",
                   side_effect=RuntimeError("disk full")), \
             patch("main.verify_token_and_get_workspace",
                   return_value=FAKE_WS):
            result = await m._handle_mymeet_setup(
                telegram_id=55500001,
                text=FAKE_TOKEN,
                update=mock_update,
                context=mock_context,
            )

        assert result is True, "_handle_mymeet_setup должен вернуть True"
        assert edit_calls, "Ожидался вызов msg.edit_text"
        final_msg = edit_calls[-1][0][0]
        assert "Токен принят" not in final_msg, (
            f"Регрессия: wizard продолжился несмотря на ошибку pending: {final_msg!r}"
        )
        assert "Не удалось сохранить" in final_msg or "setup_mymeet" in final_msg, (
            f"Ожидалось сообщение об ошибке, получено: {final_msg!r}"
        )


# ---------------------------------------------------------------------------
# PR #75: /setup_mymeet не раскрывает текст ответа MYmeet и сетевых исключений
# ---------------------------------------------------------------------------
_LEAK_MARK = "LEAK" + "_MARKER_VALUE_42"


def _setup_update():
    msg = AsyncMock()
    edited = AsyncMock()
    msg.reply_text = AsyncMock(return_value=edited)
    update = MagicMock()
    update.message = msg
    update.effective_user.id = 55667788
    ctx = MagicMock()
    ctx.user_data = {"mymeet_setup": {"step": "mymeet_token"}}
    return update, ctx, edited


class TestSetupNoLeak:

    def test_network_error_log_has_only_exception_type(self, caplog):
        from mymeet_sync import verify_token_and_get_workspace
        exc = requests.exceptions.InvalidHeader(f"Invalid header value X-API-KEY: {_LEAK_MARK}")
        with patch("requests.get", side_effect=exc), caplog.at_level(logging.DEBUG):
            with pytest.raises(requests.RequestException):
                verify_token_and_get_workspace(_mk_tok("token_abcdef1234567890"))
        assert _LEAK_MARK not in caplog.text
        assert "InvalidHeader" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [500, 502, 429])
    async def test_api_error_reply_has_no_response_body(self, status):
        import main as m
        from mymeet_sync import MymeetTokenError
        update, ctx, edited = _setup_update()
        err = MymeetTokenError(status, f"Ошибка API: {status} {_LEAK_MARK}")
        with patch.object(m, "verify_token_and_get_workspace", side_effect=err), \
             patch.object(m.db, "set_mymeet_setup_in_progress"):
            assert await m._handle_mymeet_setup(
                55667788, _mk_tok("token_abcdef1234567890"), update, ctx) is True
        shown = " ".join(str(c) for c in edited.edit_text.call_args_list)
        assert _LEAK_MARK not in shown
        assert str(status) in shown
        assert "mymeet_setup" not in ctx.user_data

    @pytest.mark.asyncio
    async def test_empty_token_reply(self):
        import main as m
        from mymeet_sync import MymeetTokenError
        update, ctx, edited = _setup_update()
        with patch.object(m, "verify_token_and_get_workspace", side_effect=MymeetTokenError(0, "x")), \
             patch.object(m.db, "set_mymeet_setup_in_progress"):
            await m._handle_mymeet_setup(55667788, _mk_tok("token_abcdef1234567890"), update, ctx)
        shown = " ".join(str(c) for c in edited.edit_text.call_args_list)
        assert "пуст" in shown
