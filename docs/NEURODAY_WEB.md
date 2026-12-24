# Neuroday Web

Веб-версия «Зиночки» для закрытой беты. **Сейчас выключена**: способа войти реальному пользователю нет, реальные
аккаунты и запись в Google не подключены. Условия запуска и открытые вопросы — в issue №78.

Telegram-бот работает отдельно, на Fly.io. Модули Web в его образ не попадают, а `staging/Dockerfile` к деплою бота
отношения не имеет.

## Режимы

| Режим | Как запускается | Вход |
|---|---|---|
| Локальный стенд | `python -m saas_demo serve`, база с `--allow-fixtures`, адрес `https://127.0.0.1` | код в локальной папке `--test-mailbox` |
| Закрытый стенд | только из кода, `NEURODAY_WEB_PREVIEW_APPROVED=1`, обычная база | пока нет |

Фоновые синхронизации требуют отдельного `NEURODAY_BACKGROUND_SYNC_APPROVED=1` сверх разрешений самих интеграций.
Каждое разрешение (`NEURODAY_*_APPROVED`) — отдельное решение Product Owner.

## Локальный запуск

Нужны Python 3.11, OpenSSL и зависимости из `requirements.txt`. Данные только синтетические.

```bash
stand=$(mktemp -d) && mkdir -m 700 "$stand/mail"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=127.0.0.1 \
  -addext subjectAltName=IP:127.0.0.1 -keyout "$stand/dev.key" -out "$stand/dev.crt"
python -m saas_demo init --db "$stand/workspace.sqlite" --allow-fixtures
python -m saas_demo serve --db "$stand/workspace.sqlite" --cert "$stand/dev.crt" --key "$stand/dev.key" \
  --test-mailbox "$stand/mail" --synthetic-workflows
```

Откройте `https://127.0.0.1:8443/`, войдите как `anna@neuroday.test`, код возьмите из последнего файла в
`$stand/mail`. Этому адресу доступны синтетические Google Calendar и Google Tasks.

На Linux с Docker стенд можно запустить в контейнере. Синтетических Google Calendar и Google Tasks в нём нет:

```bash
compose="env -u ZINA_RUNTIME -u ZINA_UID -u ZINA_GID docker compose -f staging/compose.yml --env-file staging/runtime/.env"
python3 staging/prepare.py &&
  $compose build &&
  $compose run --rm --no-deps workspace python -m saas_demo init --db /data/workspace.sqlite --allow-fixtures &&
  $compose up -d --no-build --wait
```

`prepare.py` выгружает файлы текущего коммита в `staging/runtime/context`, и Docker получает только их.
Незакоммиченные правки в образ не попадут: сделайте коммит и повторите `prepare.py` и сборку. Повторный запуск
сохраняет данные и сертификат. Для уже созданной базы пропустите строку с `init`. Если `prepare.py` сообщил об ошибке,
не собирайте образ. Сертификат действует 30 дней; чтобы получить новый, переместите папку
`staging/runtime/tls` в другое место. Папки, которые скрипт не создавал, он не изменяет.

Коды входа появятся в `staging/runtime/mail`. Остановить стенд: `$compose down`, данные останутся в `staging/runtime`.

## Проверки

| Что | Команда | В CI |
|---|---|---|
| Все тесты | `python -m pytest --ignore=test_integration.py` | Web unit tests |
| Браузерные сценарии | `python -m staging.check_browser [сценарий ...]` | Web browser scenarios |
| Контейнер (Linux, Docker) | `bash staging/check_container.sh` | Web container |

Для браузерных сценариев нужен `playwright==1.56.0`. С `NEURODAY_BROWSER_CHANNEL=chrome` используется уже
установленный Chrome, Chromium скачивать не нужно. Через 5 минут зависший прогон
останавливается вместе с браузером и стендом; изредка вспомогательный процесс может остаться. Каждый сценарий поднимает свой стенд
с новой базой на синтетических данных.

## Резервная копия

```bash
python -m staging.backup backup workspace.sqlite copy.sqlite
python -m staging.backup restore copy.sqlite restored.sqlite
```

Копия проверяется на целостность и не перезаписывает существующий файл. В неё не попадают сессии, незавершённые
входы и остатки удалённых записей. Остальные данные в копии не зашифрованы: шифрование готовится на этапе площадки.

## Аккаунты и доступ

Обычная база создаётся пустой. Синтетические аккаунты бывают только в базе с `--allow-fixtures`; номера до 1000
зарезервированы за ними, и реальный аккаунт такой номер не получит. Закрытый стенд не запустится на базе, где
они есть.

```bash
python -m saas_demo close-access --db workspace.sqlite --account 1001
python -m saas_demo open-access --db workspace.sqlite --account 1001
```

Останавливать сервис не нужно. Сразу завершаются все сессии аккаунта, запрещаются вход и новые фоновые
синхронизации. Уже начатая синхронизация может продолжить запросы к Google и MYmeet до следующей проверки доступа,
но полученное после закрытия не сохраняется. Данные и подключения Google сохраняются. После `open-access` нужно войти заново.

## Чего здесь нет

- Развёртывания на сервер: домен, прокси и порядок выкладки готовятся на этапе площадки.
- Переноса данных из бота: MVP запускается без него.
- Привязки Telegram.

Производственный календарь описан в [NEURODAY_PRODUCTION_CALENDAR.md](NEURODAY_PRODUCTION_CALENDAR.md).
