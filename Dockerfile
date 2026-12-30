FROM python:3.11-slim AS dependencies

WORKDIR /build
COPY requirements.lock .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.lock \
    && /opt/venv/bin/pip check

FROM python:3.11-slim

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN groupadd --gid 10001 account-service \
    && useradd --uid 10001 --gid account-service --no-create-home --shell /usr/sbin/nologin account-service

WORKDIR /app
COPY --from=dependencies /opt/venv /opt/venv
COPY account_service/ account_service/
COPY migrations/ migrations/
COPY docs/api/account-service.yaml docs/api/
COPY alembic.ini .

USER account-service
EXPOSE 8002
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8002/health', timeout=3).close()"]

CMD ["uvicorn", "account_service.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8002", "--workers", "1"]
