# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# Base image: Chainguard's wolfi-base (glibc + busybox + apk-tools + ca-certificates), a minimal,
# CVE-patched, daily-rebuilt base. We build BOTH stages on it instead of python:3.14-slim.
#
# Pinned by digest for reproducible builds and supply-chain integrity. ":latest" is the only free
# Chainguard tier and is rebuilt daily with security fixes; a frozen digest would stop receiving
# those fixes, so the digest is kept fresh by Renovate's dockerfile manager, which expands this ARG,
# re-resolves the digest behind ":latest", and opens a PR whenever it moves. Tag + digest together
# gives both reproducibility and patching.
ARG WOLFI_BASE=cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc

# Tailwind CLI release, one version and sha256 per architecture, since each downloads its own
# binary. Pinned, not "latest": the same commit must build the same CSS, and a "latest" URL also
# lets BuildKit reuse a cached download of an older binary without saying so. The checksum makes
# the build fail if the file at that URL is not the one reviewed here. Renovate updates each pair
# (customManagers in renovate.json5): it hashes the same-named asset of the new release, and groups
# the two architectures into one pull request so they always move together.
ARG TAILWIND_X64_VERSION=v4.3.5
ARG TAILWIND_X64_SHA256=e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc
ARG TAILWIND_ARM64_VERSION=v4.3.5
ARG TAILWIND_ARM64_SHA256=ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad

# Stage 0: Tailwind CSS, built on the BUILD machine's own platform, not the target's.
#
# The CSS is plain text, the same whatever CPU it was built on, so there is no reason to run the
# Tailwind CLI under emulation. And under emulation it crashes: the CLI is a Bun executable that
# segfaults on an x86-64 CPU without AVX, which is what QEMU presents when an Apple-silicon Mac
# builds the linux/amd64 image. --platform=$BUILDPLATFORM runs it natively there and changes
# nothing on an amd64 CI runner.
#
# ADD cannot pick a URL by architecture, so each architecture gets a stage and "tailwind" picks one
# through BUILDARCH. BuildKit only builds the stage that is actually used. Tailwind names its
# x86-64 build "x64", where Docker says "amd64".
FROM --platform=$BUILDPLATFORM ${WOLFI_BASE} AS tailwind-amd64
ARG TAILWIND_X64_VERSION
ARG TAILWIND_X64_SHA256
ADD --chmod=0555 --checksum=sha256:${TAILWIND_X64_SHA256} \
    "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_X64_VERSION}/tailwindcss-linux-x64" \
    /usr/local/bin/tailwindcss

FROM --platform=$BUILDPLATFORM ${WOLFI_BASE} AS tailwind-arm64
ARG TAILWIND_ARM64_VERSION
ARG TAILWIND_ARM64_SHA256
ADD --chmod=0555 --checksum=sha256:${TAILWIND_ARM64_SHA256} \
    "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_ARM64_VERSION}/tailwindcss-linux-arm64" \
    /usr/local/bin/tailwindcss

FROM tailwind-${BUILDARCH} AS tailwind
WORKDIR /app
# The whole context, not just the @source globs in input.css: Tailwind also detects sources
# automatically from the working directory, and some classes exist only in Python code (the search
# highlight's mark element is built in talks/templatetags/highlight.py).
COPY . /app/
RUN /usr/local/bin/tailwindcss -i /app/assets/css/input.css -o /app/tailwind.min.css --minify

# Stage 1: Builder
FROM ${WOLFI_BASE} AS builder

# uv package manager: a prebuilt static binary copied from Astral's official distroless image.
# COPY (not the curl install script) avoids uv's broken glibc detection on Wolfi.
# Pinned by version AND digest for reproducibility.
# Renovate bumps both the version tag and the digest, grouped with the uv-pre-commit hook so the two
# uv pins stay in sync (see renovate.json5).
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /usr/local/bin/

# Build dependency: the Python interpreter. Wolfi's Python is dynamically linked against the base
# image's apk-managed OpenSSL, so a fresh base patches it (unlike uv's python-build-standalone,
# which statically bundles its own OpenSSL/sqlite that the base image cannot patch). No git is
# needed: all dependencies resolve from PyPI (see uv.lock).
# libpq is unnecessary: psycopg[binary] ships it.
# No C toolchain (build-base / python-dev) is needed: every dependency ships a prebuilt wheel.
RUN apk add --no-cache \
    python-3.14

# Environment. uv is told to use ONLY the system (apk) interpreter and to never download its own
# python-build-standalone build.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON=/usr/bin/python3.14 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system \
    UV_PROJECT_ENVIRONMENT=/venv \
    PATH="/venv/bin:$PATH"

WORKDIR /app

# Copy dependency files first (for better layer caching)
COPY uv.lock pyproject.toml /app/

# How many files uv downloads at once; 50 is uv's own default. Behind a VPN, or any slow DNS
# forwarder, that burst of lookups can fail with "dns error". Lower it for such a build with
# `docker buildx bake --set '*.args.UV_CONCURRENT_DOWNLOADS=4'`. uv.lock fixes what is installed.
ARG UV_CONCURRENT_DOWNLOADS=50

# Install dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-build --no-install-project --no-default-groups --group prod

# Copy project
COPY . /app/

# The CSS from the tailwind stage, into the SOURCE static dir so collectstatic picks it up below.
COPY --from=tailwind /app/tailwind.min.css /app/static/css/tailwind.min.css

# Install project and collect static files into STATIC_ROOT.
#
# The staticfiles storage backend MUST match runtime (see docker/.env). With
# ManifestStaticFilesStorage, collectstatic content-hashes every asset and writes the
# staticfiles.json manifest the app reads to resolve {% static %} tags. If the build used
# the plain storage instead, the running app would 500 with "Missing staticfiles manifest
# entry". The default here mirrors prod; override via the build arg for a manifest-less build.
#
# The Tailwind CSS copied in above sits in the SOURCE static dir before collectstatic, so it is
# itself collected, hashed, and recorded in the manifest (base.html loads it via
# {% static 'css/tailwind.min.css' %}).
ENV DJANGO_STATIC_ROOT=/staticfiles
ARG DJANGO_STATICFILES_STORAGE=django.contrib.staticfiles.storage.ManifestStaticFilesStorage
ENV DJANGO_STATICFILES_STORAGE=${DJANGO_STATICFILES_STORAGE}
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-build --no-default-groups --group prod && \
    python manage.py collectstatic --noinput

# Stage 2: extract static files
#
# Build with Docker Buildx Bake:
#     `docker buildx bake --allow=fs.read=..` or `COMPOSE_BAKE=true docker compose up --build`
#
# A folder called "staticfiles" will be created in the current directory.
# Transfer it to the server:
#      rsync -ave "ssh" --rsync-path="sudo rsync" /path/to/staticfiles/ server:/var/cache/${APP_NAME}/staticfiles/
#
# Then set the appropriate permissions:
#   - Django does not need any permissions after collecting static files
#   - Nginx (user nginx or www-data) needs read-only permissions to serve static files
FROM scratch AS staticfiles-stage
ARG DJANGO_STATIC_ROOT=/staticfiles
COPY --from=builder ${DJANGO_STATIC_ROOT}/ /

# The same files as an image, for CI to publish. They sit in a directory of their own because
# deploy-event copies them out of a container, and Docker adds dev, etc, proc, and sys to the root of
# every container: copying the root would publish those as static files.
FROM scratch AS staticfiles-image
COPY --from=staticfiles-stage / /staticfiles/

# Stage 3: Final image
# Production runtime: only what is essential to run the app, on the same minimal wolfi-base.
# The media (DJANGO_MEDIA_ROOT) and logs (DJANGO_LOG_DIR) directories should be mounted as volumes.
# Set the correct ownership on the host (see docker/ensure_permissions.sh):
#   - Django (UID 65532) needs read and write permissions to media files and logs
#   - Nginx (user nginx or www-data) only needs read permissions to serve media files
FROM ${WOLFI_BASE} AS final

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    DJANGO_CONTAINER=true \
    PATH="/venv/bin:$PATH"

# Runtime packages, kept minimal (no curl, no vim, no compiler):
#   python-3.14  the interpreter (dynamically linked, apk-patchable OpenSSL)
#   tzdata       wolfi-base ships no zoneinfo; Django USE_TZ needs named time zones
#   libstdc++    C++ runtime for the ortools/pandas/numpy compiled extensions (manylinux wheels
#                expect it from the system; Debian shipped it implicitly, wolfi-base does not)
#   libffi       C ABI used by cffi (argon2-cffi)
# ca-certificates-bundle (outbound HTTPS: Vimeo API, TLS email, the healthcheck) and busybox
# (/bin/sh for the entrypoint) already ship in wolfi-base, as does the "nonroot" account
# (UID/GID 65532) we run as below, so no user creation is needed.
RUN apk add --no-cache \
    libffi \
    libstdc++ \
    python-3.14 \
    tzdata

WORKDIR /app

# Copy the virtual environment from the builder. Root-owned and read-only to the django user; uv
# itself is NOT copied into the final image.
COPY --from=builder --chown=root:root /venv /venv

# Copy only project files necessary for production (read-only for the django user)
COPY --from=builder --chown=root:root --chmod=0555 /app/manage.py /app/
COPY --from=builder --chown=root:root --chmod=0555 /app/event_talks /app/event_talks/
COPY --from=builder --chown=root:root --chmod=0555 /app/events /app/events/
COPY --from=builder --chown=root:root --chmod=0555 /app/staffing /app/staffing/
COPY --from=builder --chown=root:root --chmod=0555 /app/assets/svg /app/assets/svg/
COPY --from=builder --chown=root:root --chmod=0555 /app/talks /app/talks/
COPY --from=builder --chown=root:root --chmod=0555 /app/templates /app/templates/
COPY --from=builder --chown=root:root --chmod=0555 /app/users /app/users/
COPY --from=builder --chown=root:root --chmod=0555 /app/utils /app/utils/
# Compiled translation catalogs (LOCALE_PATHS = BASE_DIR / "locale"). The committed django.mo is
# read at request time by the i18n machinery; without it the UI silently falls back to English.
COPY --from=builder --chown=root:root --chmod=0555 /app/locale /app/locale/

# Staticfiles manifest only (NOT the assets, which nginx serves from its own synced copy).
# ManifestStaticFilesStorage reads staticfiles.json at request time to map each asset to its
# content-hashed name. Without this file the app 500s with "Missing staticfiles manifest entry".
#
# Mode 0555, not 0444: --chmod also applies to the auto-created /staticfiles directory, and a
# directory needs the execute (traverse) bit or the non-root django user can't open the file
# inside it. The execute bit is harmless on the JSON file itself.
COPY --from=builder --chown=root:root --chmod=0555 /staticfiles/staticfiles.json /staticfiles/staticfiles.json
# Noto Sans for the social cards, pinned to a commit with its checksum. The "main" branch URL this
# used before served whatever the font repository held that day, so two builds of the same commit
# could draw different cards. A font rarely needs an update; to take one, put the new commit in the
# URL and the sha256 of the downloaded file in --checksum, and the same two in
# scripts/fetch-card-font.sh, which local development and CI use.
ADD --chmod=0444 --checksum=sha256:ae80a5e79e4afbf493e9f4684ec4988e6a861b3598102ee48950b4b7a754cdff \
    "https://github.com/notofonts/notofonts.github.io/raw/28b15b4b43b7bed62b5cf6e6b0b5ff5846270535/fonts/NotoSans/full/variable-ttf/NotoSans%5Bwdth,wght%5D.ttf" \
    /usr/share/fonts/truetype/noto/NotoSans.ttf

# Fail the BUILD (not production) if any compiled extension cannot resolve a runtime shared library
# in this minimal image, and confirm the TLS trust store is wired up for outbound HTTPS. Cheap
# insurance for the hardened base, and it leaves no artifacts.
RUN python -c "\
    import ssl; ssl.create_default_context(); \
    import django, numpy, pandas, PIL.Image, PIL.ImageFont, argon2, psycopg; \
    from ortools.sat.python import cp_model; cp_model.CpSolver(); \
    print('native import + TLS smoke test: OK')"

# The Compose file of this release. The app does not read it: deploy-event compares it with the one on
# the server, and warns when the database or Redis there still runs an older definition.
COPY --chown=root:root --chmod=0444 ./docker/compose.yaml /app/compose.yaml

# Run entrypoint script
COPY --chown=root:root --chmod=0555 ./docker/docker-entrypoint.sh /usr/local/bin/

# Run as wolfi-base's predefined "nonroot" account (UID/GID 65532). Keep 65532 in sync with
# docker/ensure_permissions.sh, which sets ownership of the mounted media/log volumes to that UID.
USER nonroot:nonroot

# Server processes. One process runs Django's sync code on about one core, whatever the host has,
# so more processes are what lets the app use more cores. Each one holds roughly 275 MB. The .env
# can override it (WEB_CONCURRENCY), and uvicorn reads it when --workers is not given.
ENV WEB_CONCURRENCY=3

# Expose the port uvicorn listens on
EXPOSE 8000

# Healthcheck via the bundled Python (no curl/wget in the image). Asserts HTTP 200, so a redirect
# or degraded response is not read as healthy; a 4xx/5xx raises (HTTPError subclasses OSError) and
# exits non-zero.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ht/?format=json', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
# --no-proxy-headers: nginx is the only client, and Django decides what to trust from it
#   (SECURE_PROXY_SSL_HEADER, ALLAUTH_TRUSTED_PROXY_COUNT), as it did under Daphne.
# --lifespan off: Django's ASGI handler does not implement lifespan, and would log an error for it.
# --no-access-log: nginx keeps the access log, with feed tokens masked (deploy/nginx), and Django
#   logs every failed request. uvicorn's own line would repeat each request, tokens and all.
CMD ["uvicorn", "event_talks.asgi:application", "--host", "0.0.0.0", "--port", "8000", \
     "--no-proxy-headers", "--lifespan", "off", "--no-server-header", "--no-access-log", \
     "--timeout-graceful-shutdown", "30"]
