# syntax=docker/dockerfile:1

# DuckDB has no wheel for this Python yet, so it is compiled from source (about half an hour). That happens
# here, in a stage of its own that depends on nothing but this version: BuildKit reuses it until the version
# below changes, however often the app or its other dependencies do. Once PyPI has a wheel for this Python,
# delete this stage, the COPY and the install that use it, and the --no-install-package flags.
FROM python:3.15-slim-trixie AS duckdb

# Keep in step with duckdb in pyproject.toml; the build stage fails if they differ.
ARG DUCKDB_VERSION=1.5.6

RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake ninja-build \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,target=/root/.cache/pip \
    pip wheel --no-deps --wheel-dir /wheels "duckdb==${DUCKDB_VERSION}"


# The app's dependencies and code. Its compiler is for the few that ship no wheel; DuckDB isn't built here.
FROM python:3.15-slim-trixie AS build

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
# --inexact keeps uv from removing the DuckDB wheel installed below when it syncs the rest.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev --no-install-project --no-install-package duckdb
COPY --from=duckdb /wheels /wheels
RUN uv pip install --python .venv/bin/python --no-deps /wheels/*.whl
RUN .venv/bin/python - <<'PY'
import importlib.metadata as md, tomllib
locked = next(p["version"] for p in tomllib.load(open("uv.lock", "rb"))["package"] if p["name"] == "duckdb")
built = md.version("duckdb")
assert built == locked, f"The duckdb stage built {built} but uv.lock has {locked}: update DUCKDB_VERSION in the Dockerfile."
PY
COPY duck_wrangler ./duck_wrangler
COPY README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev --no-install-package duckdb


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
