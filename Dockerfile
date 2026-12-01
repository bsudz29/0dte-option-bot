FROM node:24-slim AS dashboard
WORKDIR /build
RUN npm install --global pnpm@11.25.0
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src \
    DATA_DIR=/data FRONTEND_DIR=/app/frontend/dist API_HOST=0.0.0.0 \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && groupadd --gid 10001 bot && useradd --uid 10001 --gid bot --no-create-home bot \
    && mkdir /data && chown bot:bot /data
COPY src/ ./src/
COPY --from=dashboard /build/dist ./frontend/dist/
# Private host checkouts may use 0600 files; both runtime UIDs must read code/assets.
RUN chmod -R a+rX /app/src /app/frontend/dist
USER bot
EXPOSE 8080
CMD ["python", "-m", "zero_dte.cli", "api"]
