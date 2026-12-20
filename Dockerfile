# syntax=docker/dockerfile:1.7
ARG PYTHON_VERSION=3.13

FROM ghcr.io/astral-sh/uv:0.14 AS uv

# ---- build: resolve deps into /app/.venv from the lockfile ----
FROM python:${PYTHON_VERSION}-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

# ---- runtime: slim image, non-root ----
FROM python:${PYTHON_VERSION}-slim AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/app/.venv/bin:$PATH"
# Debian's security fixes, which the python image gets only when it's rebuilt (make
# image-scan fails on fixable ones). And no pip: the app never uses it (uv installs into
# /app/.venv above), and its vendored copies of other packages would be scanned as installed.
# APT_REFRESH is new on every build (CI and make image-scan pass the time), so this layer never
# comes from the build cache: a cached one keeps the fixes of the day it was first built, and
# rebuilding a release would ship the same vulnerable packages again.
ARG APT_REFRESH=""
RUN echo "Debian packages as of ${APT_REFRESH:-the build cache}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y --root-user-action=ignore pip
RUN groupadd --system app && useradd --system --gid app --home /app app
WORKDIR /app
COPY --from=build --chown=app:app /app /app
USER app
# Shown on the GUI's settings page and in bug reports. Last, so a new commit doesn't
# invalidate the layers above. CI passes them; `make up` passes the local commit.
ARG BUILD_SHA=""
ARG BUILD_DATE=""
ENV BUILD_SHA=${BUILD_SHA} BUILD_DATE=${BUILD_DATE}
EXPOSE 8847
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8847/health/live')" || exit 1
CMD ["fastapi", "run", "app/main.py", "--host", "0.0.0.0", "--port", "8847", "--proxy-headers"]
