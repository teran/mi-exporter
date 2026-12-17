# syntax=docker/dockerfile:1

# =============================================================================
# mi-exporter — multi-stage image with the documented C06/N55 owner exception:
# dependency installation and the build happen INSIDE the builder stage (uv),
# and a minimal runtime stage copies the result. Runs non-root (S16), logs to
# STDOUT (L03, no log file).
# =============================================================================

# ---- Builder: install deps + build the project (documented C06/N55 exception).
FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim AS builder
WORKDIR /app

# netifaces (a transitive dependency of python-miio) has no prebuilt wheel for
# Python 3.14 on this platform, so it must be compiled from source. Install a
# minimal C toolchain here (build-only; the runtime stage stays slim).
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Install the locked runtime dependencies first so this heavy layer is cached
# independently of the (frequently changing) application source.
# --frozen is safe/appropriate: uv.lock is committed (S13/S24), so resolution
# is deterministic and reproducible. README.md is copied because pyproject.toml
# declares `readme = "README.md"` (the file must be present for the build).
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --no-dev --frozen --no-install-project

# Copy the application source and install the project itself into .venv
# (this is what creates the `mi-exporter` console script).
COPY src ./src
RUN uv sync --no-dev --frozen

# ---- Runtime: minimal image, copy the venv + source, run non-root.
FROM python:3.14-slim AS runtime
WORKDIR /app

# Create a non-root user (least privilege, S16).
RUN useradd --system --uid 10001 --create-home appuser

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1

USER appuser

EXPOSE 8080 8081

# 12-factor: logs to STDOUT (L03). No TLS in-process (S01) — terminated at the
# reverse proxy.
ENTRYPOINT ["mi-exporter"]
