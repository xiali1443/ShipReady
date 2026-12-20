FROM node:22-bookworm-slim AS frontend-build
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci --no-audit
COPY frontend/index.html frontend/tsconfig.json frontend/vite.config.ts ./
COPY frontend/src/ ./src/
COPY examples/offline-project/ /examples/offline-project/
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    SHIPREADY_DATA_DIR=/app/var/shipready
WORKDIR /app
COPY requirements.lock ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && pip install --no-cache-dir -r requirements.lock \
    && python -m playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 shipready \
    && useradd --create-home --uid 10001 --gid 10001 shipready \
    && install -d -m 0700 -o shipready -g shipready /app/var/shipready \
    && install -m 0600 -o shipready -g shipready /dev/null /app/var/shipready/.volume-root
COPY shipready/ ./shipready/
COPY --from=frontend-build /ui/dist ./frontend/dist
USER 10001:10001
EXPOSE 7860
HEALTHCHECK --interval=5s --timeout=3s --start-period=10s --retries=12 \
    CMD ["python", "-c", "import json, urllib.request as u; p = u.build_opener(u.ProxyHandler({})); a = p.open('http://127.0.0.1:7860/api/health', timeout=2); w = p.open('http://127.0.0.1:7860/', timeout=2); raise SystemExit(not (json.load(a).get('status') == 'ok' and w.headers.get_content_type() == 'text/html'))"]
CMD ["python","-m","uvicorn","shipready.api:app","--host","0.0.0.0","--port","7860","--workers","1"]
