FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    AGENTFORGE_ENV=production \
    AGENTFORGE_HOST=0.0.0.0

WORKDIR /app

# Create unprivileged runtime user before copying application files.
RUN addgroup --system --gid 10001 agentforge \
    && adduser --system --uid 10001 --ingroup agentforge --home /nonexistent agentforge

COPY requirements.lock pyproject.toml README.md ./
RUN pip install --no-cache-dir -r requirements.lock

COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src

RUN pip install --no-cache-dir --no-deps . \
    && chown -R agentforge:agentforge /app

USER agentforge

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", 8000)}/health', timeout=3)" || exit 1

CMD ["python", "-m", "agentforge.deployment"]
