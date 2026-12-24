# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e

# Reproducibility contract (do not weaken without reading this):
#   * base image      pinned by digest (Dependabot `docker` bumps tag + digest)
#   * Python packages installed ONLY from a hashed requirements file that the
#     builder stage derives from uv.lock with `uv export --locked` (the build
#     fails if uv.lock is stale against pyproject.toml), and installed with
#     `--require-hashes`. uv.lock is the single source: there is no second
#     committed file that could drift from it.
#   * build tools    pinned with hashes (docker/build/requirements.txt)
#   * Debian packages   upgraded and installed from the snapshot.debian.org timestamps in
#                       docker/build/debian.sources, so security fixes arrive by bumping them
#   * timestamps         SOURCE_DATE_EPOCH + rewrite-timestamp (scripts/verify_reproducible_build.py)

# Build stage
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS builder

WORKDIR /app

ARG SOURCE_DATE_EPOCH

# uv and Hatchling, pinned with hashes.
COPY docker/build/requirements.txt /tmp/build-requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: --timeout 600 --retries 10 \
        -r /tmp/build-requirements.txt

# Derive the hashed runtime requirements from uv.lock. `--locked` refuses a lock
# that does not match pyproject.toml. The bot (python-telegram-bot) and monitor
# (rich) extras are baked in; dev and research groups are not.
COPY pyproject.toml uv.lock ./
RUN uv export --locked --no-dev --no-emit-project --extra bot --extra monitor \
        --format requirements-txt --no-header -o /app/requirements.lock.txt

# Build the same Python wheel used by local installs, including the hft CLI.
COPY src/ ./src/
RUN python -m hatchling build --target wheel --directory /tmp/wheels

# Runtime stage
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

WORKDIR /app

# P2-d (2026-04-27): bake commit SHA + build timestamp into the image so the
# startup banner can read them and Prometheus can expose
# `hft_build_info{git_sha,build_ts}=1` for image-drift detection across
# services. Use --build-arg from CI / Makefile or pass directly to `docker build`.
ARG GIT_SHA=unknown
ARG BUILD_TS=unknown
ARG SOURCE_DATE_EPOCH
ENV HFT_GIT_SHA=${GIT_SHA} \
    HFT_BUILD_TS=${BUILD_TS}
RUN echo "${GIT_SHA}" > /app/REVISION && echo "${BUILD_TS}" > /app/BUILD_TS

# Create non-root user
RUN groupadd -g 1000 hftuser && useradd -m -u 1000 -g hftuser hftuser

# Install system dependencies (including libfaketime for simulation date spoofing)
COPY --chmod=0644 docker/build/debian.sources /etc/apt/sources.list.d/debian.sources
RUN apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 upgrade -y --no-install-recommends \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        libfaketime \
        curl \
        tzdata \
    && rm -rf /var/lib/apt/lists/* /var/log/apt /var/log/dpkg.log /var/log/alternatives.log /var/cache/ldconfig/aux-cache

# Default container timezone (override with TZ env if needed)
ENV TZ=Asia/Taipei

# Copy source code first
COPY pyproject.toml .
COPY --from=builder /app/requirements.lock.txt ./requirements.lock.txt
COPY --from=builder /tmp/wheels/*.whl /tmp/wheels/
COPY src/ ./src/
COPY config/ ./config/
COPY scripts/ ./scripts/

# Install dependencies into system python (in container) from the hashed lock.
# The lock already contains the bot (python-telegram-bot) and monitor (rich)
# extras and every transitive dependency, so nothing is resolved at build time:
# `--no-deps` makes pip install exactly the listed files and `--require-hashes`
# refuses any file whose sha256 is not in the lock. `pip check` fails the build
# if the installed set is internally inconsistent.
ENV PIP_DEFAULT_TIMEOUT=600
RUN pip install --no-cache-dir --timeout 600 --retries 10 \
        --require-hashes --no-deps --only-binary=:all: -r requirements.lock.txt \
    && pip check
# Install the application wheel without re-resolving its locked dependencies.
RUN pip install --no-cache-dir --no-deps /tmp/wheels/*.whl && pip check

# Create directories for data/wal and set permissions
RUN mkdir -p .wal data && chown -R hftuser:hftuser /app

# P1 forensics: core-dump destination owned by hftuser. The host bind-mounts
# ./.cores here; pair with host `kernel.core_pattern=/var/cores/core.%e.%p.%t`.
RUN mkdir -p /var/cores && chown hftuser:hftuser /var/cores

# Switch to non-root user
USER hftuser

# Expose metrics port
EXPOSE 9090

# Set python path
ENV PYTHONPATH="${PYTHONPATH}:/app/src"
# Limit glibc malloc arenas to prevent multi-thread memory fragmentation.
# Default (8*cores) causes hundreds of MB of wasted anonymous segments.
ENV MALLOC_ARENA_MAX=2

# Entrypoint default (overridden by command)
CMD ["python", "-m", "hft_platform", "run"]
