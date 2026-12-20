# LinkIQ app for Apple `container` (also builds with docker). SIE runs on SIE Cloud (LINKIQ_SIE_API_KEY).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends socat && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY linkiq linkiq
COPY web web
RUN uv sync --locked --no-dev
ENV LINKIQ_STATE=/state DO_NOT_TRACK=1 PATH=/app/.venv/bin:$PATH
EXPOSE 8300
# Saved sources point at 127.0.0.1:55432, so forward that to the Postgres container (PG_HOST).
CMD socat TCP-LISTEN:55432,bind=127.0.0.1,fork,reuseaddr TCP:${PG_HOST}:5432 & \
    exec uvicorn linkiq.app:app --host 0.0.0.0 --port 8300
