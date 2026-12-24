# Isolated Neuroday Web stand on synthetic data. Not the bot image and not a production image.
# The digest fixes the exact image. Update it together with the tag.
FROM python:3.11.18-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir $(grep -E '^(aiohttp|cryptography)==' requirements.txt)
# test_staging_image.py compares this list with what the application really imports.
COPY saas_demo.py demo_core.py demo_otp.py demo_workflows.py production_calendar.py \
     my_tasks.py mymeet_payload.py \
     neuroday_analytics.py neuroday_calendar_projection.py neuroday_calendar_read_transport.py \
     neuroday_commands.py neuroday_contacts.py neuroday_daily_jobs.py neuroday_daily_notifications.py \
     neuroday_daily_runner.py neuroday_google_calendar.py neuroday_google_tasks.py neuroday_imports.py \
     neuroday_integrations.py neuroday_mymeet_projection.py neuroday_mymeet_read.py \
     neuroday_preferences.py neuroday_speechkit.py neuroday_tasks_sync.py neuroday_telemost.py \
     neuroday_web_guard.py ./
COPY calendar_data ./calendar_data
COPY demo_web ./demo_web
COPY staging/backup.py ./staging/backup.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
CMD ["python", "-m", "saas_demo", "serve", "--db", "/data/workspace.sqlite", \
     "--cert", "/tls/dev.crt", "--key", "/tls/dev.key", "--test-mailbox", "/mail"]
