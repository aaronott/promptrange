# syntax=docker/dockerfile:1
#
# promptrange in a container. Build and run with compose (compose.yaml), which
# applies the runtime hardening: published on 127.0.0.1 only, read-only root
# filesystem, all capabilities dropped, no privilege escalation.
#
# Base images are pinned by digest, so a rebuild can't silently pick up a
# different image. To update: docker pull the tag, then copy the new digest
# from `docker inspect --format '{{index .RepoDigests 0}}' <tag>`.

FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
# Dependencies first, from the lockfile only, so code changes don't
# reinstall them. --frozen: install exactly uv.lock, hashes checked.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY promptrange ./promptrange
COPY attacks ./attacks
RUN uv sync --frozen --no-dev \
 # World-readable, owned by root: the app user can run the code but not change it.
 && chmod -R u=rwX,go=rX /app

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
# No API key here, ever: it is passed in at run time (see compose.yaml).
RUN groupadd --gid 10001 promptrange \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin promptrange \
 && mkdir /data && chown 10001:10001 /data && chmod 700 /data
COPY --from=build --chown=root:root /app /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PROMPTRANGE_DATA=/data \
    PROMPTRANGE_CONTAINER=1 \
    PROMPTRANGE_LOCAL_BASE=http://host.docker.internal:11434
USER 10001:10001
WORKDIR /app
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"]
ENTRYPOINT ["promptrange"]
# 0.0.0.0 inside the container only; compose publishes it on the host's
# 127.0.0.1, so nothing outside this machine can reach it.
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]
