# Руководство администратора — Зинаида Сергеевна

Документ для человека, который обслуживает бота в production:
добавляет пользователей, ротирует секреты, следит за здоровьем сервиса.

---

## Реестр внешних сервисов и интеграций

### Google Cloud — OAuth действующего Telegram-бота

Сверка от 10 декабря 2026 года. По данным владельца продукта, проект
Google Cloud называется `ZinaidaSergeevnaBot`, Project ID —
`zinaidasergeevnabot`, организация — `smtss.ru`. Владелец или группа
администраторов IAM отдельно не подтверждены. Имя приложения Fly.io
`calendar-bot-anatolii` относится к хостингу.

- **Web client 1** обслуживает действующего Telegram-бота на Fly.io.
  Историческая инструкция описывает режим Testing. Текущий статус
  публикации не проверен.
- **Neuroday Staging** — отдельный клиент типа Web application для
  тестового Neuroday. Зарегистрированный callback по данным владельца
  продукта — `https://test.neuroday.online/api/integrations/google/callback`.
  Оба клиента находятся в Google Auth Platform → Clients. Тестовые
  аккаунты проверяют в Audience, администраторов — в IAM.
- Код `auth.py` читает `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` и
  `OAUTH_REDIRECT_URI`. Историческое руководство указывает Fly.io как
  хранилище конфигурации production. `GOOGLE_SA_KEY` относится к отдельному
  сервисному аккаунту Sheets, поэтому из него нельзя делать вывод о
  принадлежности OAuth-клиента. Сессия CLI Fly.io на дату сверки истекла,
  актуальные метаданные секретов не подтверждены.
- Для восстановления доступа владелец или администратор IAM открывает
  проект `zinaidasergeevnabot` под авторизованным Google-аккаунтом, сверяет
  redirect URI бота с записью в Clients и фиксирует название, Project ID
  и управляющего в IAM. Для технической проверки предоставляет доступ
  на чтение к этому проекту. Client Secret и пользовательские токены
  для проверки не нужны.
- Для Neuroday Staging применяются отдельный Web OAuth-клиент, собственный
  callback и отдельное хранилище. Процедура проверки тестового клиента
  зафиксирована в [INTEGRATION-001](https://github.com/AnatoliyZakharov/ZinaidaSergeevnaBot/pull/62).

[Google Cloud — управление проектами](https://console.cloud.google.com/cloud-resource-manager)
· [Google Auth Platform — клиенты](https://console.cloud.google.com/auth/clients)

---

## 1. Добавление нового пользователя

Бот использует Google OAuth. Пока приложение в **режиме тестирования**
(Publishing status: Testing в Google Cloud Console), к нему могут подключиться
только явно добавленные тестовые пользователи.

### Шаг 1 — Добавить Google-аккаунт в список тестовых пользователей

1. Открой [Google Cloud Console → OAuth consent screen](https://console.cloud.google.com/apis/credentials/consent).
2. Выбери проект бота (убедись, что выбран правильный — смотри название в заголовке).
3. Прокрути вниз до раздела **Test users**.
4. Нажми **+ Add users**.
5. Введи Gmail-адрес нового пользователя, нажми **Save**.

После добавления пользователь может сразу авторизоваться через /connect
в Telegram-боте. Добавление вступает в силу немедленно.

### Если нужно открыть доступ широкой аудитории

Перевести приложение в **Production** (кнопка **Publish App** на экране consent).
Google потребует пройти верификацию (обычно несколько дней).

---

## 2. Управление секретами (Fly.io)

### Просмотр списка секретов
```bash
fly secrets list --app calendar-bot-anatolii
```

### Установка или обновление секрета
```bash
fly secrets set ИМЯ=значение --app calendar-bot-anatolii
```

### Ротация ENCRYPTION_KEY

Перед ротацией проверь, что зашифрованных данных нет:
```bash
fly ssh console --app calendar-bot-anatolii
sqlite3 /data/bot.db "SELECT COUNT(*) FROM users WHERE mymeet_token IS NOT NULL OR mymeet_pending_token IS NOT NULL;"
```

Если 0 — безопасно ротировать:
```bash
fly secrets set ENCRYPTION_KEY=$(python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())") --app calendar-bot-anatolii
```

### Текущие секреты (имена)

| Имя | Описание |
|-----|----------|
| TELEGRAM_TOKEN | Токен Telegram-бота |
| ENCRYPTION_KEY | Fernet-ключ для MYmeet-токенов |
| GOOGLE_CLIENT_ID | OAuth Client ID |
| GOOGLE_CLIENT_SECRET | OAuth Client Secret |
| GOOGLE_SA_KEY | Service Account JSON |
| YANDEX_API_KEY | Yandex Cloud API key |
| YANDEX_FOLDER_ID | Yandex Cloud folder ID |
| YANDEX_TELEMOST_TOKEN | Яндекс Телемост токен |
| MYMEET_TOKEN | MYmeet API токен |
| OAUTH_REDIRECT_URI | Redirect URI для Google OAuth |
| DB_PATH | Путь к SQLite: /data/bot.db |
| ADMIN_TELEGRAM_ID | Telegram ID администратора |

---

## 3. Проверка состояния

```bash
# Логи
fly logs --app calendar-bot-anatolii

# Только ошибки
fly logs --app calendar-bot-anatolii | grep ERROR

# Статус машины
fly status --app calendar-bot-anatolii

# Доступ к SQLite
fly ssh console --app calendar-bot-anatolii
sqlite3 /data/bot.db
SELECT telegram_id, telegram_username, mymeet_setup_done FROM users;
```

---

## 4. Перезапуск бота

```bash
fly machine restart --app calendar-bot-anatolii
```

---

## 5. Деплой

Деплой происходит **автоматически** при merge в main через GitHub Actions.
Ручной деплой не нужен.

---

## 6. Частые проблемы

| Симптом | Причина | Решение |
|---------|---------|---------|
| «Error 403: access_denied» при Google OAuth | Не добавлен в Test users | Google Cloud Console → OAuth consent screen → Test users → Add users |
| Бот не отвечает | Машина упала | fly status, fly logs, fly machine restart |
| /setup_mymeet — «Не удалось сохранить данные» | ENCRYPTION_KEY не задан | fly secrets set ENCRYPTION_KEY=... |
| Токены не расшифровываются | Ключ изменился | Пользователю пересетапиться через /setup_mymeet |
