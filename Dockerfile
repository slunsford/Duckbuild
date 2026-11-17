# syntax=docker/dockerfile:1

# The build stage has a compiler because DuckDB has no wheel for this Python yet, so uv builds it
# from source. Once PyPI has one, this stage needs only uv. The final stage never gets the compiler.
FROM python:3.15-slim-trixie AS build

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake ninja-build \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY duck_wrangler ./duck_wrangler
COPY README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev


FROM python:3.15-slim-trixie

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 duck-wrangler \
    && mkdir -p /var/lib/duck-wrangler/artifacts /var/lib/duck-wrangler/work \
    && chown -R duck-wrangler /var/lib/duck-wrangler

# The virtualenv has absolute paths, so it goes to the same place it was built.
COPY --from=build /app /app
WORKDIR /app
USER duck-wrangler
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
CMD ["duck-wrangler", "web"]
