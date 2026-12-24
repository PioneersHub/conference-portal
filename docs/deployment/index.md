---
icon: lucide/server
---

# Production deployment

Everything needed to run the site in production lives in the
[`docker/`](https://github.com/PioneersHub/conference-portal/blob/main/docker) directory: a
multi-stage Dockerfile, a Buildx Bake definition, a Compose file for the app and its PostgreSQL
database, and the supporting shell scripts. Nginx terminates TLS in front of the container and
serves static and media files directly from disk.

## The docker/ directory

| File                                                                                                                   | Purpose                                                                         |
| ---------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| [`Dockerfile`](https://github.com/PioneersHub/conference-portal/blob/main/docker/Dockerfile)                           | Multi-stage build: builder, static-files export, hardened runtime               |
| [`docker-bake.hcl`](https://github.com/PioneersHub/conference-portal/blob/main/docker/docker-bake.hcl)                 | Buildx Bake definition for the `django` and `staticfiles-export` targets        |
| [`compose.yaml`](https://github.com/PioneersHub/conference-portal/blob/main/docker/compose.yaml)                       | Production Compose file: PostgreSQL 19 + Redis 8 + the Django app               |
| [`compose.local.yaml`](https://github.com/PioneersHub/conference-portal/blob/main/docker/compose.local.yaml)           | Local override: serve static files from Django, mount `.local/` dirs            |
| [`postgres/10-app-role.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/postgres/10-app-role.sh) | Creates the database account of the app; mounted into the PostgreSQL container  |
| [`docker-entrypoint.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/docker-entrypoint.sh)       | Container entrypoint: run migrations (with retry), then start uvicorn           |
| [`ensure_permissions.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/ensure_permissions.sh)     | Host-side script that sets ownership of the media, log, and static dirs         |
| [`backup_db.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/backup_db.sh)                       | Timestamped `pg_dump` of the running database (see [Operations](operations.md)) |
| [`deploy/deploy-event.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/deploy/deploy-event.sh)   | Server-side forced-command deploy script (see [CI/CD](ci-cd.md))                |
| `.env`                                                                                                                 | Compose environment file (runtime configuration, see below)                     |

## Build targets

One Bake build produces two artifacts. Building them together is deliberate: the `staticfiles.json`
manifest baked into the app image is guaranteed to match the exported assets, so content-hashed
`{% static %}` URLs can never drift out of sync with what nginx serves.

### django (the runtime app)

A multi-stage image built on Chainguard's hardened, minimal
[`wolfi-base`](https://images.chainguard.dev/directory/image/wolfi-base/overview), pinned by digest
(Renovate keeps the digest fresh so daily CVE rebuilds still land).

- **Builder stage:** `uv` (copied as a static binary from Astral's distroless image) installs the
    locked production dependencies against Wolfi's apk-managed Python 3.14, the standalone Tailwind
    CSS binary compiles the stylesheet, and `collectstatic` runs with `ManifestStaticFilesStorage`
    so every asset gets a content-hashed name.
- **Runtime stage:** only `python-3.14`, `tzdata`, `libstdc++`, and `libffi` are added on top of the
    base. No shell tooling (no `curl`, no `vim`, no compiler). The virtualenv and app code are
    copied in root-owned and read-only.
- **Non-root:** the container runs as wolfi-base's predefined `nonroot` account (UID/GID **65532**).
    No user is created at build time.
- **uvicorn:** the default command runs `uvicorn event_talks.asgi:application` on port 8000 with
    `WEB_CONCURRENCY` worker processes (default 3). One process runs Django's sync code on about one
    core, so the worker count is what lets the app use more cores; each worker holds roughly 275 MB.
    It sets `--no-proxy-headers`, because Django decides what to trust from nginx, and
    `--lifespan off`, because Django's ASGI handler has no lifespan support. The entrypoint applies
    database migrations first (three attempts, then it refuses to start rather than serve a
    half-migrated schema).
- **Pure-Python health check:** since the image has no `curl` or `wget`, the `HEALTHCHECK` probes
    `http://127.0.0.1:8000/ht/?format=json` with `urllib` and asserts HTTP 200, so a redirect or a
    degraded response is never read as healthy.

`compose.yaml` runs three services: **PostgreSQL 19** (`db`, on Chainguard's `postgres` image),
**Redis 8** (`redis:8-alpine`, cache-only with persistence disabled, `maxmemory 256mb`,
`allkeys-lru` for shared Q&A rate limits, branding cache, and OAuth tokens across uvicorn workers),
and the hardened **Django** container. `compose.yaml` adds runtime hardening on top of all three: a
read-only root filesystem, Linux capabilities dropped, `no-new-privileges`, and a small `tmpfs` on
`/tmp` (the only writable paths of the app are the mounted media and log volumes and `/tmp`).
uvicorn is published on `127.0.0.1:8000` only; nginx is the public entry point.

PostgreSQL and Redis each share an internal network with the app, so neither reaches the other nor
the internet. The app signs in to PostgreSQL as `APP_DB_USER`, which owns the tables but is no
superuser, and Redis asks for a password. A server set up before December 2026 has to be
[moved to these settings](operations.md#move-an-older-server-to-its-own-database-account-and-a-redis-password)
once.

### staticfiles (the asset export)

A `scratch`-based stage containing nothing but the collected, content-hashed static files. Locally,
Bake exports it to `docker/staticfiles/` on disk. In CI it is pushed to GHCR as its own image
(`conference-portal-static`) that the server extracts during deploy.

### Chainguard images in production

The base image of the app (`wolfi-base`) and the database image (`postgres`) come from Chainguard's
free tier, pinned as `latest` plus a digest. Only the current `latest` is sure to download without a
login, so keep the pins fresh:

- **Update the digests, build, and deploy on the same day.** The pinned images are then the current
    ones. Update the `postgres` digest in `compose.yaml` and `.github/workflows/checks.yml`
    together; Renovate does both in one pull request.
- **Pull before you stop anything.** `docker compose pull db` shows whether the image is available
    while the site is still up. A server that already runs the pinned image does not download it
    again, but a new server does.
- **If a pinned digest is refused,** move to the current one instead of removing the pin. CI pulls
    the database image too, so its PostgreSQL job fails for the same reason and needs the same fix.
- **Do not switch an existing site to `postgres:19-trixie`** by changing only the image. It sorts
    text with another library version, so indexes on text columns can return wrong results. Changing
    to it needs a dump and a restore into a new volume.

A new `postgres` digest can also bring a new major version. See
[Upgrade PostgreSQL](operations.md#upgrade-postgresql-to-a-new-major-version). For local testing
with another image, see
[Full stack in Docker](../development/docker-local.md#if-the-pinned-chainguard-image-does-not-download).

## Manual build and run

The automated pipeline in [CI/CD](ci-cd.md) is the normal path. The manual flow below is useful for
a first-time server setup or an offline build.

### Build

```bash
cd docker
docker buildx bake --allow=fs.read=..
```

This builds both targets: the `django` image is loaded into the local daemon and the static files
land in `docker/staticfiles/`.

### Run

```bash
# Prepare directories
sudo mkdir -p ${MEDIA_DIR} ${STATIC_DIR} ${LOGS_DIR}

# Copy static files
mv docker/staticfiles/* ${STATIC_DIR}/

# Set permissions for the deploy account, Nginx, and Django (UID 65532)
sudo APP_DOMAIN=talks.example.com DEPLOY_USER=<deploy-user> ./docker/ensure_permissions.sh

# Start PostgreSQL and Django
cd docker
docker compose up -d
```

!!! warning "UID migration: 10000 to 65532"

    The container's Django user changed from UID **10000** to **65532** (Chainguard's nonroot
    convention). On a server that was set up before this change, the mounted media and log volumes are
    still owned by 10000, so the new container cannot write to them. Re-run `ensure_permissions.sh` (its
    defaults are now 65532) **before or with** the deploy to re-own them:
    `sudo APP_DOMAIN=<target> DEPLOY_USER=<deploy-user> ./docker/ensure_permissions.sh`. The UID is set
    in `docker/Dockerfile` and mirrored in `ensure_permissions.sh`; there is no security difference
    between 10000 and 65532, so re-owning to 65532 is simplest.

## ensure_permissions.sh

The app container and nginx need different access to the same host directories.
[`ensure_permissions.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/ensure_permissions.sh)
(run as root on the host) sets that up in one shot:

| Directory    | Default path                            | Owner                       | Access                                              |
| ------------ | --------------------------------------- | --------------------------- | --------------------------------------------------- |
| Static files | `/var/cache/${APP_DOMAIN}/staticfiles/` | deploy account, nginx group | deploy account read/write, nginx read (`755`/`644`) |
| Media        | `/var/opt/${APP_DOMAIN}/media/`         | Django (65532), nginx group | Django read/write, nginx read                       |
| Logs         | `/var/log/${APP_DOMAIN}/`               | Django (65532)              | Django read/write only                              |

`APP_DOMAIN` is required, and the script stops before changing anything when it is missing. The
other settings are optional environment variables: `MEDIA_DIR`, `LOGS_DIR`, `STATIC_DIR`,
`NGINX_GID` (default: the group of the `nginx` or `www-data` user; required when neither exists),
`DJANGO_UID`/`DJANGO_GID` (default 65532), and `DEPLOY_USER` (default: the user who ran `sudo`).

The static directory belongs to the deploy account because `deploy-event` writes the assets into it
without sudo, with the same `755`/`644` modes (see
[CI/CD](ci-cd.md#4-ownership-so-the-deploy-needs-no-sudo)). The app container never mounts it: the
`staticfiles.json` manifest it needs is in the image. The script refuses to run when it cannot tell
who the deploy account is, rather than guess `root`. When it finishes, it lists the three
directories with their owners and modes, so check there that the paths and the nginx group are
right. When `DEFAULT_EVENT` is set, the script also pre-creates the event's `talk_images/`
subdirectory under media.

## Environment files

`docker/.env` is the Compose environment file. It configures both the containers themselves
(`CONTAINER_PREFIX`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `APP_DB_USER`,
`APP_DB_PASSWORD`, `REDIS_PASSWORD`, `IMAGE_NAME`, `IMAGE_TAG`, the
`MOUNT_MEDIA_ROOT`/`MOUNT_LOGS_DIR` host paths) and the Django app inside, since `compose.yaml`
passes the whole file to the container via `env_file`. It holds every production secret, so make it
readable for its owner only: `chmod 600 .env`.

Two variables matter at **build** time as well: `DJANGO_STATIC_ROOT` and
`DJANGO_STATICFILES_STORAGE` are forwarded as build args, and the storage backend used during
`collectstatic` must match the runtime backend. If the build used the plain storage but the app runs
with `ManifestStaticFilesStorage`, every page would 500 with "Missing staticfiles manifest entry".

!!! note "Keep the two env files in sync"

    `django-vars.env` (local development) and `docker/.env` (Docker Compose) document the same
    variables. When you add, rename, or remove a variable in one, update the other in the same commit.
    See [django-vars.env](https://github.com/PioneersHub/conference-portal/blob/main/django-vars.env)
    for the full annotated reference.

Each deployment target keeps its own `.env` on its own server; the image itself is event-agnostic.
Nothing site-specific is baked in at build time.

## Where to go next

- [CI/CD pipeline](ci-cd.md) - the automated, tag-driven build and deploy via GitHub Actions and
    GHCR, including the one-time server setup and rollback.
- [Nginx](nginx.md) - the reverse proxy in front of uvicorn: TLS, security headers, rate limiting,
    and static file serving.
- [Operations](operations.md) - day-two concerns: backups, health checks, logs, and the Pretalx
    detect cron.
