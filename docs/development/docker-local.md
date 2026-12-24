---
icon: lucide/container
---

# Full stack in Docker

Production-like local testing: the Django image and PostgreSQL run in Docker, just like on the
server. Nginx is not required because Django can serve the exported static files itself when
`DJANGO_SERVE_STATIC_LOCALLY=true`.

All `docker compose` commands below combine `compose.yaml` with `compose.local.yaml`. The local
overlay sets `DJANGO_SERVE_STATIC_LOCALLY=true` and mounts the `.local/` folders (static files,
media, logs) into the container. A shell alias keeps the commands short:

```bash
alias dcl='docker compose -f compose.yaml -f compose.local.yaml'
```

Run all compose commands from the `docker/` directory; that is where `compose.yaml` and the `.env`
file live.

!!! warning "Always use both compose files"

    A bare `docker compose` (without `-f compose.local.yaml`) uses the production paths from
    `compose.yaml`: `/var/log/talks.pycon.de` and `/var/opt/talks.pycon.de/media`. On Docker Desktop or
    Colima those live inside the Linux VM, not on your Mac, so Docker creates them there owned by `root`
    and the container (which runs as UID 65532) cannot write its log files. Django then starts without
    them, sends every log line to the console instead, and prints this warning on startup:

    ```
    WARNING: log files disabled, logging to the console instead: /logs is not writable. ...
    ```

    Changing ownership of the path on the host does not help, because that is not the directory the
    container sees. Use the `dcl` alias everywhere and the logs go to `.local/logs` in the repository
    instead.

## 1. Prepare local folders

From the repository root:

```bash
mkdir -p .local/media .local/logs .local/staticfiles
```

If you get a mount permission error later, fix ownership once:

```bash
sudo chown -R "$USER":"$(id -gn)" .local
chmod -R u+rwX .local
```

## 2. Build the image and export static files

The image must be built with Bake, not `docker compose build`: the bake file defines two targets,
the app image and a `staticfiles-export` target that dumps the collected, content-hashed assets to
`docker/staticfiles`. Building both with the same tag guarantees the `staticfiles.json` manifest
baked into the image matches the exported files.

!!! danger "Bake does not read `.env`, so export the image name first"

    `docker compose` interpolates `${IMAGE_NAME}` and `${IMAGE_TAG}` from `docker/.env`, so it runs
    `talks.pycon.de-django:latest`. **Bake does not read `.env` at all**: its variables come only from
    the real environment, so it falls back to the defaults in `docker/docker-bake.hcl` and tags the
    image `conference-portal:latest`.

    Build without exporting anything and the two names never meet. Bake succeeds, `dcl up -d` starts the
    *previous* `talks.pycon.de-django:latest`, and your changes appear to have been ignored, which looks
    exactly like a stale build cache but is not. Check with
    `docker images | grep -E 'conference-portal|talks.pycon.de-django'`: two images, two timestamps.

    Bake and compose read the same two variable *names* (`IMAGE_NAME`, `IMAGE_TAG`), so exporting them
    once is enough. Only the defaults differ, and deliberately: bake's `conference-portal` is the
    event-agnostic name CI publishes to GHCR, while `.env` carries the per-deployment name.

Export both names from `.env`, then build:

```bash
cd docker

# Bake takes its variables from the environment, not from .env. Same names compose uses.
export IMAGE_NAME="$(grep -E '^IMAGE_NAME=' .env | cut -d= -f2-)"
export IMAGE_TAG="$(grep -E '^IMAGE_TAG=' .env | cut -d= -f2-)"

rm -rf staticfiles                       # buildx does not clean stale files
docker buildx bake --allow=fs.read=..    # builds linux/amd64 by default
rm -rf ../.local/staticfiles
mv staticfiles ../.local/staticfiles
```

Confirm the tag bake will use before a long build, and that it matches what compose will run:

```bash
docker buildx bake --allow=fs.read=.. --print | grep -A2 '"tags"'
dcl config | grep 'image: talks'
```

!!! warning "Do not `source .env` to do this"

    `set -a; source ./.env; set +a` looks like the obvious shortcut, but it aborts partway:
    `DJANGO_SECRET_KEY` contains an unquoted `&`, so the shell stops with `parse error near '&'` and
    every variable *after* that line is silently left unset. The two targeted `export` lines above avoid
    the problem, and are all bake needs.

!!! note "Why move the export?"

    `compose.local.yaml` mounts `../.local/staticfiles` into the container at `DJANGO_STATIC_ROOT`, so
    Django serves exactly the files that were collected during the build.

!!! tip "Rebuilding after a template or static change"

    Templates and the static manifest are baked into the image, so editing a template on the host
    changes nothing until you rebuild and recreate the container. In a new shell, export `IMAGE_NAME`
    and `IMAGE_TAG` again first, as above:

    ```bash
    rm -rf staticfiles
    docker buildx bake --allow=fs.read=..
    rm -rf ../.local/staticfiles
    mv staticfiles ../.local/staticfiles
    dcl up -d --force-recreate django
    ```

## 3. Start Postgres

```bash
dcl up -d --wait db
```

The database credentials come from `docker/.env`: `POSTGRES_USER` is the superuser, and
`APP_DB_USER` is the account the app signs in with. The first start of an empty volume creates both.
If your volume is older, create the second one with
`dcl exec -T db bash /var/lib/postgres/initdb/10-app-role.sh`. The compose file waits for the
Postgres healthcheck before starting Django.

### If the pinned Chainguard image does not download

`compose.yaml` and the `Dockerfile` pin Chainguard images as `latest` plus a digest. `latest` moves
almost daily, so the pinned digest is soon an older build. The free tier only promises the current
`latest`: older digests usually still download, but Chainguard can refuse one or ask for a login. A
machine that already has the image is not affected.

For local testing you do not need the exact digest or a Chainguard account. Change the `image:` line
of the `db` service in your copy of `compose.yaml` to one of these, and do not commit it:

- `cgr.dev/chainguard/postgres:latest`, if it is still PostgreSQL 19. Check with:

    ```bash
    docker run --rm --pull always --entrypoint postgres cgr.dev/chainguard/postgres:latest --version
    ```

- `postgres:19-trixie`, the official image. Start it with an empty volume: the two images sort text
    with different library versions, so PostgreSQL warns about a collation mismatch on a volume that
    the other image created. `dcl down -v` deletes the local database volume. This image looks for
    start scripts in another folder, so run
    `dcl exec -T db bash /var/lib/postgres/initdb/10-app-role.sh` once before you start Django.

`scripts/dev-setup.sh` can also take the image from a variable. From the repository root:

```bash
DEV_DB_IMAGE=postgres:19-trixie RESTORE_BACKUP=path/to/postgres-backup.sql scripts/dev-setup.sh
```

If the base image of the app (`wolfi-base`) is the one that fails, follow
[step 2](#2-build-the-image-and-export-static-files) in full, including the exported names and the
moved static files, but replace its `docker buildx bake` line with this one:

```bash
docker buildx bake --allow=fs.read=.. \
    --set '*.args.WOLFI_BASE=cgr.dev/chainguard/wolfi-base:latest'
```

Production always uses the pinned digests. See
[Chainguard images](../deployment/index.md#chainguard-images-in-production).

## 4. (Optional) Restore a database backup

Skip this step if you do not have a backup to restore.

=== "pg_dump (single database)"

    ```bash
    # Drop and recreate the target database first
    dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d postgres \
      -c "DROP DATABASE IF EXISTS \"$POSTGRES_DB\";"'
    dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d postgres \
      -c "CREATE DATABASE \"$POSTGRES_DB\";"'

    # Then import the backup, and make the app's account the owner of the tables
    cat /path/to/backup.sql | dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
    dcl exec -T db bash /var/lib/postgres/initdb/10-app-role.sh
    ```

    A dump from a server names that server's accounts. psql prints `role "..." does not exist` for them
    and goes on; the last command sets the owner.

=== "pg_dumpall (full cluster)"

    ```bash
    cat /path/to/backup-all.sql | dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d postgres'
    dcl exec -T db bash /var/lib/postgres/initdb/10-app-role.sh
    ```

## 5. Start Django

```bash
dcl up -d
```

The container entrypoint runs migrations on startup. Django listens on `127.0.0.1:8000` (the port
mapping is bound to localhost only).

## 6. Verify

```bash
dcl ps
dcl logs -f django
curl -fsS "http://127.0.0.1:8000/ht/?format=json"
```

The `/ht/` endpoint is the django-health-check status page; the container's own healthcheck polls
the same URL, so `dcl ps` should show the `django` service as `healthy` after about a minute
(`start_period` covers the entrypoint migrations).

This stack has no mail server. To sign in, set
`DJANGO_EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend` in `docker/.env`, run
`dcl up -d django`, request a code on the login page, and read it with `dcl logs django`. Section 7
has the command that creates a superuser. Never do this on a public server: the codes and addresses
of everyone who signs in would be in the container log.

`/ht/` is public, so it leaves out the checks with side effects. Log in as staff and open
`/ht/storage/` to run the same checks plus a storage write, read, and delete.

## 7. Running commands in the container

From the `docker/` directory, prefix any management command with `dcl exec django`:

```bash
dcl exec django python manage.py shell
dcl exec django python manage.py shell -v 0 -c "from talks.models import Talk; print(Talk.objects.count())"
dcl exec django python manage.py createsuperuser --email=testing@example.com
dcl exec django python manage.py import_pretalx_talks --event-slug pyconde-pydata-2026
dcl exec django python manage.py dumpdata talks.Rating --indent 2 > ratings.json
```

!!! warning "The container filesystem is read-only"

    The Django container runs with a read-only root filesystem, all Linux capabilities dropped, and
    `no-new-privileges`. The app can only write to the mounted media and logs volumes and to a `/tmp`
    tmpfs. If a command needs to write elsewhere, that is a sign it should not run in production either.

## Full rebuild, in one block

The same steps as above, for when you want to paste rather than read. Restoring the backup is the
only optional part.

```bash
cd /path/to/conference-portal
mkdir -p .local/media .local/logs .local/staticfiles

cd docker
alias dcl='docker compose -f compose.yaml -f compose.local.yaml'

# Bake reads the environment, not .env (see step 2). Without these two exports the build is
# tagged conference-portal:latest and compose keeps running the previous image.
export IMAGE_NAME="$(grep -E '^IMAGE_NAME=' .env | cut -d= -f2-)"
export IMAGE_TAG="$(grep -E '^IMAGE_TAG=' .env | cut -d= -f2-)"

dcl down
rm -rf staticfiles
docker buildx bake --allow=fs.read=..
rm -rf ../.local/staticfiles
mv staticfiles ../.local/staticfiles

dcl up -d --wait db

# Optional: start from a backup instead of an empty database.
dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d postgres \
  -c "DROP DATABASE IF EXISTS \"$POSTGRES_DB\";"'
dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d postgres \
  -c "CREATE DATABASE \"$POSTGRES_DB\";"'
cat /path/to/backup.sql | dcl exec -T db sh -lc 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
dcl exec -T db bash /var/lib/postgres/initdb/10-app-role.sh

dcl up -d
dcl ps
curl -fsS "http://127.0.0.1:8000/ht/?format=json"
dcl logs -f django
```

A healthy stack answers `/ht/` with every public check `OK`, including `Cache` (Redis) and
`Database`:

```json
{"Cache(alias='default')": "OK", "Database(alias='default')": "OK", "Disk(path='/')": "OK", "Memory": "OK"}
```
