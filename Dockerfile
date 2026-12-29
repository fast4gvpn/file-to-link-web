FROM python:3.12-slim

ARG INSTALL_TELEGRAM=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000 \
    DATABASE_URL=sqlite:////app/data/filelink.db \
    ADMIN_ENABLED=true \
    WEB_UPLOAD_ENABLED=true \
    STORAGE_BACKEND=telegram

WORKDIR /app

COPY requirements-web.txt requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements-web.txt \
    && (python -m pip install --no-cache-dir cryptg || true) \
    && if [ "$INSTALL_TELEGRAM" = "true" ]; then python -m pip install --no-cache-dir -r requirements.txt; fi

RUN groupadd --gid 10001 bot && useradd --uid 10001 --gid bot --create-home bot \
    && install -d -o bot -g bot /app/uploads /app/data \
    && chmod -R 775 /app/uploads /app/data

COPY config.py docker_start.py ./
COPY admin/ admin/
COPY api/ api/
COPY app/ app/
COPY bot/ bot/
COPY cache/ cache/
COPY db/ db/
COPY static/ static/

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('PORT', '8000') + '/health', timeout=3).close()"

CMD ["python", "-I", "/app/docker_start.py"]
