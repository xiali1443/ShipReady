FROM node:22-bookworm-slim AS frontend-build
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci --no-audit
COPY frontend/ ./
COPY examples/offline-project/ /examples/offline-project/
RUN npm run build

FROM python:3.12-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers SHIPREADY_DATA_DIR=/app/var/shipready
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock \
    && python -m playwright install --with-deps chromium \
    && useradd --create-home --uid 10001 shipready \
    && mkdir -p /app/var/shipready \
    && chown -R shipready:shipready /app/var
COPY shipready/ ./shipready/
COPY --from=frontend-build /ui/dist ./frontend/dist
USER shipready
EXPOSE 7860
CMD ["python","-m","uvicorn","shipready.api:app","--host","0.0.0.0","--port","7860"]
