# BBQ Cook Home Assistant app (add-on) image.
# Build context is this folder (bbq_cook/): the Python package bbq/ lives here and is the
# same source the standalone app runs (pyproject.toml at the repo root points at it).
ARG BUILD_FROM=ghcr.io/home-assistant/base-python:3.14-alpine3.24-2026.11.1
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY bbq /app/bbq
COPY run.sh /run.sh
RUN chmod a+x /run.sh && python3 -m compileall -q /app/bbq

# Plain process under Docker's init (config.yaml init: true), not the base image's s6:
# SIGTERM goes straight to the app, which saves the cook and exits within a second or two.
ENTRYPOINT []
CMD ["/run.sh"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8099/healthz"]

ARG BUILD_VERSION=1.0.2
ARG BUILD_ARCH=amd64
LABEL \
    io.hass.version="${BUILD_VERSION}" \
    io.hass.type="app" \
    io.hass.arch="${BUILD_ARCH}" \
    io.hass.name="BBQ Cook" \
    io.hass.description="Sidekick chef for a kamado" \
    org.opencontainers.image.title="Home Assistant App: BBQ Cook" \
    org.opencontainers.image.description="Sidekick chef for a kamado: guided cook, vent coach, alarms." \
    org.opencontainers.image.version="${BUILD_VERSION}"
