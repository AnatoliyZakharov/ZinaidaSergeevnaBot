FROM python:3.11-slim-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir \
    $(grep -E '^(aiohttp|python-telegram-bot)==' requirements.txt)
COPY demo_core.py demo_otp.py demo_workflows.py my_tasks.py saas_demo.py ./
COPY demo_web ./demo_web
COPY staging/backup.py ./staging/backup.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
CMD ["python", "-m", "saas_demo", "serve", "--db", "/data/workspace.sqlite", "--cert", "/tls/dev.crt", "--key", "/tls/dev.key"]
