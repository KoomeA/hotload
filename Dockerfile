FROM node:22-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
# The legal pages (Terms, Privacy, Copyright) are built from docs/legal: fill their placeholders before you deploy.
COPY docs/legal/ /docs/legal/
RUN npm run build

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 hotload \
    && mkdir /data && chown hotload:hotload /data
# /data must exist in the image and belong to the app user: Docker copies its owner into a new named volume mounted there.
# Without it the volume is root-owned and the app (not root) cannot write the database or downloads.
WORKDIR /app
COPY pyproject.toml constraints.txt README.md LICENSE ./
COPY src ./src
# The postgres extra: the hosted service runs on PostgreSQL (preflight fails on SQLite when plans are enforced).
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -c constraints.txt ".[postgres]"
COPY --from=web /web/build /app/web
USER hotload
ENV HOTLOAD_DATA_DIR=/data HOTLOAD_WEB_DIR=/app/web
EXPOSE 8000
CMD ["uvicorn", "hotload.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
