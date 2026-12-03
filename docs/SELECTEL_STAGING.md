# ZINA-SAAS-003 · Selectel staging

Стенд наследует синтетическое приложение [Draft PR №56](https://github.com/AnatoliyZakharov/ZinaidaSergeevnaBot/pull/56) на `228bb5b2c46d7acc3ddc5003e5dfc123dc3180dd` и границы [архитектуры PR №55](https://github.com/AnatoliyZakharov/ZinaidaSergeevnaBot/pull/55). Приложение не подключается к Fly, Telegram API и Google. Telegram-команды выполняются симулятором без polling. Для настоящего тестового Telegram потребуется выделенная идентичность и отдельная приёмка.

## Доступ и подготовка ОС

TCP/22 на стороне клиента соединяется, но проверка OpenSSH завершилась `Connection timed out during banner exchange`. Ключ SSH-сервера не получен. Параметры инстанса известны из панели со слов владельца. Подлинность, фактическое состояние и конфигурацию Ubuntu следует подтвердить по серийной консоли и затем по SSH. [Консоль Selectel](https://docs.selectel.ru/cloud-servers/manage/connect-to-server/)

В консоли проверьте `systemctl status ssh.socket ssh.service`, `ss -ltn 'sport = :22'`, последние события `journalctl -u ssh.socket -u ssh.service` и правила групп безопасности. Получите независимый отпечаток `sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. Когда сервер начнёт отвечать, сравните предъявленный ключ с консольным отпечатком и добавьте его в выделенный локальный known_hosts. При расхождении остановите подключение. SSH использует `~/.ssh/zina-selectel` и `StrictHostKeyChecking=yes`.

После входа подтвердите версию ОС, архитектуру, диски, память, обновления, слушающие сокеты и журналы SSH. Ubuntu 26.04 Resolute поддерживается Docker Engine официально. Используйте apt-репозиторий Docker для проверенного codename, включая compose plugin. Приложение внутри контейнера использует Python 3.11. [Поддерживаемые версии и установка](https://docs.docker.com/engine/install/ubuntu/)

На свежем сервере примените обновления безопасности и настройте unattended-upgrades. Создайте отдельного sudo-администратора, скопируйте только публичный ключ и подтвердите новый SSH-вход и sudo в отдельной сессии. Проверьте возможность входа через панель до изменения sshd. Закройте парольный SSH и SSH root, проверьте `sshd -t` и эффективные правила `sshd -T`, перечитайте конфигурацию с открытой исходной сессией. Убедитесь в новом входе. Примените ограничение TCP/22 по доверенному CIDR в группе безопасности Selectel и в UFW. Остальные входящие порты не требуются. Используйте Fail2ban с backend systemd, проверяйте `fail2ban-client status sshd` и доступ в панели при тестировании. При блокировке восстановите доступ через консоль и узкие правила группы безопасности/UFW. [Управление доступом](https://docs.selectel.ru/security-guide/manage-access/)

Запустите `bash staging/check_egress.sh` на VPS. HTTP 401/403/404 после успешного TLS означает сетевую достижимость, а полномочия интеграции остаются непроверенными. Проверьте отдельно браузер OAuth callback, если он появится в дальнейшем. Биллинг, платные бэкапы и изменение размера сервера в этот сценарий не входят.

## Развёртывание

Используйте checkout проверенного SHA и обычного администратора. Docker CLI должен быть доступен через sudo, без добавления оператора в группу docker. Секреты и production-Фернет не нужны.

```bash
cd staging
./prepare.sh
sudo docker compose --env-file runtime/.env run --build --rm --no-deps workspace \
  python -m saas_demo init --db /data/workspace.sqlite
sudo docker compose --env-file runtime/.env up -d --wait --wait-timeout 90
sudo docker compose --env-file runtime/.env ps
```

Команда init предназначена для пустого каталога. Повторный запуск использует существующую синтетическую БД. HTTPS слушает только `127.0.0.1:8443` на Linux-хосте. Compose использует сеть хоста ради этого loopback; следует проверить `ss -ltn 'sport = :8443'` перед доступом. Контейнер работает без root и capabilities, с read-only rootfs и ограничениями 256 МиБ RAM, 0,5 CPU и 64 PID. Приватный каталог runtime исключён из Git и Docker build context. Healthcheck проверяет HTTPS с выданным стенду сертификатом. Настроены restart policy и локальная ротация журналов.

С рабочей машины с закреплённым SSH host key:

```bash
ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile=~/.ssh/zina-selectel-known-hosts \
  -i ~/.ssh/zina-selectel -L 127.0.0.1:8443:127.0.0.1:8443 staging-admin@SELECTEL_IP
```

Демонстрационный адрес после развёртывания — `https://127.0.0.1:8443/` через туннель. Доверяйте только сертификату стенда, сверив SHA-256 по уже проверенному SSH-каналу. Для браузера используйте отдельный профиль. Привязка в интерфейсе подтверждается в другом SSH-сеансе через `sudo docker compose --env-file runtime/.env exec -T workspace python -m saas_demo telegram --db /data/workspace.sqlite --actor 1 --text '/web_link КОД'`. Для Бориса используется actor 2. Сессии, коды и ключи не сохраняются в отчётах.

## Проверки и восстановление

CI поднимает контейнер на Linux, проверяет браузерный сценарий для двух профилей, выполняет 96 HTTPS-запросов с параллелизмом 8 и печатает Docker stats и объём каталога базы. На VPS повторите эти измерения и параллельно запишите `free -m`, `df -h /`, `uptime` и `sudo docker stats --no-stream`. Результаты CI характеризуют сборку на runner, а не VPS с 10% долей CPU.

Снимите SQLite Online Backup внутри контейнера:

```bash
sudo docker compose --env-file runtime/.env exec -T workspace \
  python -m staging.backup backup /data/workspace.sqlite /data/backup-001.sqlite
sudo docker compose --env-file runtime/.env stop workspace
sudo docker compose --env-file runtime/.env run --rm --no-deps workspace \
  python -m staging.backup restore /data/backup-001.sqlite /data/restored-001.sqlite
```

Проверьте восстановленную копию как отдельный файл. Если она нужна на месте рабочей БД, сначала отложите старую БД вместе с возможными WAL/SHM в отдельный закрытый каталог при остановленном сервисе. Только после отсутствия старых sidecar-файлов переключите проверенную копию на рабочее имя, сохранив владельца и 0600. Повторите health и синтетическую авторизацию. В восстановленной копии прежние сессии и коды уже отозваны. Запишите RPO/RTO и включайте регулярные бэкапы лишь после проверки восстановления и согласования способа хранения.

## Вход по электронной почте

Браузерная форма создаёт отдельное синтетическое пространство по адресу вида
`anna@example.test` и паролю от 12 символов. Почтовый провайдер и SMS не
подключены. Этот контур не проверяет владение реальным адресом и принимает
только `example.test`. Существующие пространства сохраняются. Telegram-адаптер
остаётся доступен для отдельных регрессионных тестов общих команд.
