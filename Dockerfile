# One image, one Cloud Run service: FastAPI serves the API and the built SPA from the same
# origin (server/app/main.py mounts client/dist). Two services would mean CORS config, two
# deploys and a second URL to keep in sync — none of which this app needs.

FROM node:22-alpine AS client
WORKDIR /client
COPY client/package*.json ./
RUN npm ci
COPY client/ ./
# No VITE_API_URL here on purpose: unset means the SPA calls its own origin at runtime, so
# the image works on any Cloud Run URL / custom domain without a rebuild.
RUN npm run build


FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# ffmpeg burns the BRD's "policy watermark" (LE-AC-12) into a customer export
# (services/watermark.py, services/delivery.py's background ticker) — fonts-dejavu-core
# is installed specifically so watermark.py's known font path resolves without depending
# on fontconfig's own default-config discovery, which turned out fragile in testing.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fontconfig fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server/ ./server/
# Ship the app's bytecode. PYTHONDONTWRITEBYTECODE (above) stops a worker from caching it at
# runtime, so without this every worker compiled the app's ~4.8 MB of source on every boot:
# about 0.6 CPU-seconds, ~9% of a worker's import of app.main, measured in this image.
RUN python -m compileall -q /app/server/app
COPY --from=client /client/dist ./client/dist

WORKDIR /app/server
# Workers: 4 by default (request queuing under concurrent load). WEB_CONCURRENCY overrides it
# at `docker run` without a rebuild. Several workers are safe: the background tickers run only
# in the process holding the Postgres leader lock (main.py lifespan,
# db.try_acquire_ticker_leadership), not once per worker.
#
# --timeout-worker-healthcheck: uvicorn pings each worker from 0.5s after spawning it and
# SIGKILLs one that has not answered within this many seconds (default 5). A worker cannot
# answer before its interpreter is up, and all four import app.main at once, several CPU-seconds
# each. On a busy VM (the old container keeps serving during a deploy) the first worker missed
# the 5s ping, was killed and restarted from scratch ("Child process [8] died"), and the new
# container failed the deploy health check (production deploy of 2026-12-10). Reproduced with
# `docker run --cpus=1`; 60 removes the kill. The option needs uvicorn >= 0.37.
# Cloud Run injects $PORT.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} \
    --workers ${WEB_CONCURRENCY:-4} --timeout-worker-healthcheck 60
