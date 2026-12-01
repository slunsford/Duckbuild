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
COPY duckbuild ./duckbuild
COPY README.md LICENSE NOTICE ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev --no-install-package duckdb


# The semantic layer: MetricFlow doesn't support Python 3.15 yet, so it gets a Python 3.14 that uv installs, and a
# virtualenv of its own. Both sit at fixed paths, which the final image keeps.
FROM python:3.15-slim-trixie AS semantic

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_PREFERENCE=only-managed

RUN uv python install 3.14
WORKDIR /app/semantic
COPY semantic/pyproject.toml semantic/uv.lock semantic/.python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY semantic/duckbuild_semantic ./duckbuild_semantic
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:3.15-slim-trixie

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 duckbuild \
    && mkdir -p /var/lib/duckbuild/artifacts /var/lib/duckbuild/work /var/lib/duckbuild/dbt \
    && chown -R duckbuild /var/lib/duckbuild

# The updater drives Docker through the host's socket: the CLI and its Compose plugin, both static binaries.
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker/compose-bin:v5.1.1 /docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose

# The virtualenv has absolute paths, so it goes to the same place it was built.
COPY --from=build /app /app
COPY --from=semantic /opt/python /opt/python
COPY --from=semantic /app/semantic/.venv /app/semantic/.venv
# What a host needs beside .env. The updater copies compose.yaml and Caddyfile from each new image, and a new
# host can take all three from the image it will run.
COPY compose.yaml Caddyfile .env.example /app/deploy/

# The publish workflow names the version (a release's, or the branch), the commit, and the repository it publishes
# to, which the updater follows: a fork's images follow the fork.
ARG DUCKBUILD_VERSION=
ARG DUCKBUILD_REVISION=
ARG DUCKBUILD_REPOSITORY=
ENV DUCKBUILD_VERSION=${DUCKBUILD_VERSION} DUCKBUILD_REVISION=${DUCKBUILD_REVISION}
LABEL org.opencontainers.image.version=${DUCKBUILD_VERSION} org.opencontainers.image.revision=${DUCKBUILD_REVISION} \
      dev.duckbuild.repository=${DUCKBUILD_REPOSITORY}

WORKDIR /app
USER duckbuild
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
CMD ["duckbuild", "web"]
