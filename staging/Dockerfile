FROM python:3.11-slim-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir \
    $(grep -E '^(aiohttp|python-telegram-bot|cryptography)==' requirements.txt)
ARG STAGING_UID=10001
ARG STAGING_GID=10001
COPY --chown=${STAGING_UID}:${STAGING_GID} production_calendar.py demo_core.py demo_otp.py demo_workflows.py neuroday_integrations.py neuroday_preferences.py neuroday_contacts.py neuroday_task_ingest.py neuroday_google_tasks.py neuroday_tasks_sync.py neuroday_commands.py neuroday_analytics.py neuroday_telegram_link.py neuroday_google_calendar.py neuroday_calendar_read_transport.py neuroday_calendar_projection.py neuroday_imports.py mymeet_payload.py neuroday_mymeet_projection.py neuroday_mymeet_read.py my_tasks.py neuroday_speechkit.py neuroday_telemost.py neuroday_daily_jobs.py neuroday_daily_runner.py neuroday_daily_notifications.py saas_demo.py ./
COPY --chown=${STAGING_UID}:${STAGING_GID} calendar_data ./calendar_data
COPY --chown=${STAGING_UID}:${STAGING_GID} demo_web ./demo_web
COPY --chown=${STAGING_UID}:${STAGING_GID} staging/backup.py ./staging/backup.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
CMD ["python", "-m", "saas_demo", "serve", "--db", "/data/workspace.sqlite", "--cert", "/tls/dev.crt", "--key", "/tls/dev.key"]
