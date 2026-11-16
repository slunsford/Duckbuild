# syntax=docker/dockerfile:1
FROM python:3.15-slim-trixie

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY conducktor ./conducktor
COPY README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

RUN useradd --system --uid 10001 conducktor \
    && mkdir -p /var/lib/conducktor/artifacts /var/lib/conducktor/work \
    && chown -R conducktor /var/lib/conducktor
USER conducktor
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
CMD ["conducktor", "web"]
