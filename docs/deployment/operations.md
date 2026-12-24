---
icon: lucide/activity
---

# Operations

This runbook covers daily production tasks: database backups, health checks, logs, scheduled Pretalx
checks, rollbacks, and volume permissions. For image builds and initial server setup, see
[Production deployment](index.md) and [CI/CD](ci-cd.md).

## Database backups

[`docker/backup_db.sh`](https://github.com/PioneersHub/conference-portal/blob/main/docker/backup_db.sh)
runs `pg_dump` inside the PostgreSQL container and writes one timestamped `.sql` dump per run.

Run a backup on the production host with the three required environment variables set:

```bash
POSTGRES_CONTAINER=talks.pycon.de-postgres BKP_DIR=/var/backups/talks BACKUP_KEEP=14 \
    ./docker/backup_db.sh
```

- `POSTGRES_CONTAINER`: name of the running PostgreSQL container (`${CONTAINER_PREFIX}-postgres` in
    `compose.yaml`).
- `BKP_DIR`: host directory where `${BKP_DIR}/<YYYY-MM-DD_HH-MM-SS>-postgres-backup.sql` is written.
- `BACKUP_KEEP`: how many of the newest dumps to keep. The script deletes the older ones after each
    successful run, because a dump also holds the data of people who have deleted their account
    since.

The script reads `POSTGRES_USER` and `POSTGRES_DB` from inside the container. It writes to a
`.partial` temporary file first and renames the file only after `pg_dump` succeeds. If `pg_dump`
fails, the script removes the temporary file, deletes no older backups, and exits non-zero so cron
alerts you.

Only the account that runs the script can read the dumps. They leave out the rows of the session
table, because each key in them is a working login: after a restore, everyone has to sign in again.

Copy `BKP_DIR` to an off-host backup target regularly so a disk failure does not destroy your
backups. The dumps are plain text with the data of attendees, so encrypt them before they leave the
server, for example with [`age`](https://github.com/FiloSottile/age), and delete old copies there
too.

### Restore a backup

To restore a backup on the host, stop the Django container, recreate the database, pipe the SQL file
into `psql`, and start Django again. See the exact commands in
[Full stack in Docker](../development/docker-local.md#4-optional-restore-a-database-backup) and
[Rollback and migrations](ci-cd.md#rollback-and-migrations).

## Remove expired sessions

Sessions live in the database, and Django deletes expired ones only on request. A session can hold
the email address of someone who started to sign in and never had an account, so run this every day,
from the crontab of the account that runs the backup:

```text
17 4 * * * docker exec talks.pycon.de-django python manage.py clearsessions
```

A deleted account needs no job: its sessions and its address in the admin history go with it. It
stays in the backups until they are pruned.

## Update a server that already runs

A deploy changes only the image of the app. When a release changes one of these, update it by hand:

- `compose.yaml` and the folder `docker/postgres`: look at the new file first.
    - If its volume for PostgreSQL has another name, follow
        [Upgrade PostgreSQL](#upgrade-postgresql-to-a-new-major-version). If `.env` has no
        `APP_DB_USER` either, the new file does not work yet. So in step 1 there, between the `cp`
        commands and the `pull`, copy the folder `docker/postgres` and change `.env` as in step 3 of
        [the next section](#move-an-older-server-to-its-own-database-account-and-a-redis-password). At
        the end, change the password of `POSTGRES_USER` as in its step 5.
    - Otherwise, if `.env` has no `APP_DB_USER`, follow
        [the next section](#move-an-older-server-to-its-own-database-account-and-a-redis-password).
    - Otherwise copy both, and run `docker compose up -d --no-build --wait`.
- `deploy-event`: set up the [provenance check](ci-cd.md#verifying-provenance-on-the-server), run
    `chmod 600 .env`, and
    [install the script again](ci-cd.md#3-install-the-deploy-script-once-per-server). Without the
    first two, it stops every deploy.
- The Nginx files: follow the [install steps](nginx.md#install-steps) without `ln -s` and `certbot`.
    Keep the domain, the certificate lines, and the port of this server.
- `backup_db.sh`: set `BACKUP_KEEP` in the cron job before you copy the script. Its first run
    deletes all but that many dumps, so move older ones away if you want to keep them.
- The cron jobs: [remove expired sessions](#remove-expired-sessions) every day.

A value in `.env` wins over a new default. Compare the file with `docker/.env` from the repository,
above all these settings, whose value in the template was changed in December 2026:

| Setting                    | Old value  | Now          | Why                                                                    |
| -------------------------- | ---------- | ------------ | ---------------------------------------------------------------------- |
| `LOGIN_CODE_IP_RATE_LIMIT` | `60/5m/ip` | `1000/5m/ip` | A venue shares one address, so most people there would get no code     |
| `LOG_EMAIL_HASH`           | `False`    | `True`       | `False` writes email addresses to the logs                             |
| `DJANGO_CONN_MAX_AGE`      | `60`       | `0`          | Kept connections can use up those of PostgreSQL                        |
| `SECURE_HSTS_PRELOAD`      | `true`     | `false`      | Browsers may then put the whole domain on a list that is hard to leave |

The app reads `.env` when its container is created, so a change takes effect with the next deploy or
with `docker compose up -d --no-build`.

## Move an older server to its own database account and a Redis password

Until December 2026, the app signed in to PostgreSQL as `POSTGRES_USER`, which is a superuser, and
Redis had no password. A server set up before then keeps working, but a newer `compose.yaml` does
not start without three new settings. Move the server when you can restart the database. This takes
the site down for a minute or two, and it empties the cache, which only resets the rate limits.

Run every command in the directory of the site's `compose.yaml`.

1. Take a [backup](#database-backups).

2. Copy `docker/compose.yaml` and the folder `docker/postgres` from the repository, both next to
    `.env`. Keep a copy of the old `compose.yaml`. If its volume for PostgreSQL has another name
    than the new one, stop here: the new file would start an empty database. That is the
    [upgrade to a new major version](#upgrade-postgresql-to-a-new-major-version).

3. In `.env`, add an account name that is not `POSTGRES_USER`, and two new passwords. Create each
    with `openssl rand -hex 32`, because other characters can break the URLs:

    ```text
    APP_DB_USER=<account>
    APP_DB_PASSWORD=<password-1>
    REDIS_PASSWORD=<password-2>
    ```

    Then change the two URLs to match:

    ```text
    DATABASE_URL=postgres://<account>:<password-1>@db:5432/<POSTGRES_DB>
    DJANGO_CACHE_URL=redis://:<password-2>@redis:6379/0
    ```

4. Restart the database, create the account, and start the rest:

    ```bash
    docker compose stop django
    docker compose up -d --wait db redis
    docker compose exec -T db bash /var/lib/postgres/initdb/10-app-role.sh
    docker compose up -d --no-build --wait
    ```

    The script makes the account the owner of the database and of every table. Running it twice does
    no harm. If Django stops with "permission denied for table django_migrations", the script did
    not run.

5. The old password of `POSTGRES_USER` was in `DATABASE_URL`, so change it, here and in `.env`:

    ```bash
    docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\\password"'
    ```

To go back, restore the old `compose.yaml` and the two old URLs. After step 5, the password in the
old `DATABASE_URL` no longer works: put the new one of `POSTGRES_USER` there. This account can still
read and change every table.

## Upgrade PostgreSQL to a new major version

The data files of one major version do not open in another, so a new major version needs a dump and
a restore. Each major version has its own volume (`${CONTAINER_PREFIX}-pgdata-19`), and the old
volume stays untouched for a rollback.

!!! warning "A new volume name starts an empty database"

    Never copy a `compose.yaml` with a new volume name to a server as part of a normal deploy. Django
    would migrate the empty database and serve a site without data.

The image is Chainguard's `postgres:latest`, the only free tag, so an update of the pinned digest
can bring a new major version. CI then fails in the step "Same PostgreSQL major version as the
production volume". Handle that pull request in this order:

1. Leave it open until you have time for the migration, but do not wait long. The servers keep
    running the image they have, without new security fixes. CI and new machines have to download
    the old digest, which [Chainguard can refuse](index.md#chainguard-images-in-production).
2. On its branch, change the number in the volume name in `compose.yaml`, so that CI passes.
3. Migrate every site with the `compose.yaml` from that branch.
4. Merge it right after the last site. Before that, the main branch would put a migrated site back
    on its old data; merged too early, it would start the other sites with an empty database.

### Migrate one site

First rehearse the restore: start the new image as a separate container on the server, and load a
fresh dump into it. Then migrate one site at a time. Run every command in the directory that holds
the site's `compose.yaml`, with the new file next to it as `compose.new.yaml`.

1. Keep a copy of the current files, and pull the new images while the site is still up:

    ```bash
    cp -p compose.yaml compose.yaml.old
    cp -p .env .env.old
    docker compose -f compose.new.yaml pull db redis
    ```

2. Stop Django, and check that nothing else is connected. The second command must print `0`:

    ```bash
    docker compose stop django
    docker compose exec -T db sh -c 'psql -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    SELECT count(*) FROM pg_stat_activity
    WHERE backend_type = 'client backend' AND pid <> pg_backend_pid();
    SQL
    ```

3. Record the row count of every table and the position of every sequence, to compare later.
    `django_session` is left out, because the dump does not contain the sessions:

    ```bash
    cat > counts.sql <<'SQL'
    SELECT format('SELECT %L, count(*) FROM %I.%I;', tablename, schemaname, tablename)
    FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'django_session' ORDER BY tablename COLLATE "C" \gexec
    SELECT format('SELECT %L, last_value, is_called FROM %I.%I;', sequencename, schemaname, sequencename)
    FROM pg_sequences WHERE schemaname = 'public' ORDER BY sequencename COLLATE "C" \gexec
    SQL
    docker compose exec -T db sh -c \
        'psql -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < counts.sql > counts.old
    ```

4. Dump the database with [`backup_db.sh`](#database-backups), and copy the dump to another machine.
    `tail -8 <dump>.sql` must show `PostgreSQL database dump complete`.

5. Remove the old container. Its volume stays:

    ```bash
    docker compose rm --stop --force db
    ```

6. Install the new `compose.yaml`, and start only the database:

    ```bash
    cp compose.new.yaml compose.yaml
    docker compose up -d --wait db
    ```

7. Restore the dump. The first error stops the restore and undoes it. The script then gives all
    tables to `APP_DB_USER`, also those of a dump from before that account existed:

    ```bash
    docker compose exec -T db sh -c \
        'psql -q -v ON_ERROR_STOP=1 --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
        < <dump>.sql
    docker compose exec -T db bash /var/lib/postgres/initdb/10-app-role.sh
    docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c ANALYZE'
    ```

8. Compare with the old database. `diff` must print nothing:

    ```bash
    docker compose exec -T db sh -c \
        'psql -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < counts.sql > counts.new
    diff counts.old counts.new
    ```

9. Start Django and wait until it is healthy:

    ```bash
    docker compose up -d --no-build --wait
    ```

Remove the old volume when the site has run on the new version for a while. Until then, it is the
way back.

### Go back to the old version

The old volume still holds the data from before the migration. Anything written since Django started
on the new version is only in the new database, so dump that one first if the site was already open.
The old `.env` belongs to the old volume: it names the database account that exists there, and the
image that fits its tables. If you have deployed a newer release since the migration, that deploy
removed the CSS and JavaScript of the old image. In that case,
[deploy the old release](ci-cd.md#rollback) again after the commands below.

```bash
docker compose stop django
docker compose rm --stop --force db
cp -p compose.yaml.old compose.yaml
cp -p .env.old .env
docker compose up -d --no-build --wait
```

Before you try the migration again, remove the new volume
(`docker volume rm <prefix>-pgdata-<new>`). A restore into a half-filled database fails.

## Health checks

The public health endpoint `/ht/` uses `django-health-check` and returns HTTP 200 when healthy. The
answer is JSON with the state of each check and nothing else, whatever format you ask for:

```bash
curl -fsS "https://talks.pycon.de/ht/"
```

`/ht/` runs four side-effect-free checks:

- Cache (Redis 8)
- Database (PostgreSQL 19)
- Disk (`psutil`)
- Memory (`psutil`)

Mail and storage are excluded from public `/ht/`:

- Mail opens an outbound SMTP or Mailgun connection on every hit and can trigger false deploy
    rollbacks during an email-provider outage. Monitor mail delivery separately.
- Storage writes, reads, and deletes a file on every hit. To test storage health, sign in as a staff
    user and open `/ht/storage/` (non-staff users receive HTTP 404). That page also shows the error
    of a failed check, with paths and host names.

The container `HEALTHCHECK` probes `/ht/?format=json` with Python's `urllib` and requires HTTP 200.
The `start_period` in `compose.yaml` allows startup migrations to finish before health failures
count. `deploy-event` gates every deploy on this container health status.

## Logs

The app writes structured logs (`structlog` and `django-structlog`) as colored text to container
stdout and as one JSON object per line under `DJANGO_LOGS_DIR`. `SharedTimedRotatingFileHandler`
(`utils/log_rotation.py`) rotates files daily at midnight using a lock file so multiple uvicorn
workers never overwrite rotated archives.

| File         | Contents                                              | Retained       |
| ------------ | ----------------------------------------------------- | -------------- |
| `django.log` | Root, `django`, and app `INFO`+ events                | 30 daily files |
| `error.log`  | `ERROR`+ from requests, security, DB, and app loggers | 90 daily files |
| `auth.log`   | Authentication events from the `auth` logger          | 90 daily files |

Each request log line includes `request_id` and `user_id` so you can trace one request across log
entries. Client IP addresses are omitted from general app logs. `auth.log` is the one exception, on
purpose: each login and logout records the client IP, and so does a wrong password while
`ADMIN_PASSWORD_LOGIN` is on. The file keeps 90 days. A wrong login code leaves no line there; the
nginx access log has those requests with their IP. Finding and blocking an attack on the sign-in
needs the IP, which is a legitimate interest under GDPR Art. 6(1)(f). Name this in the privacy
notice. Keep `LOG_EMAIL_HASH=True` (the default) in production so log files store keyed HMAC hashes
rather than clear-text email addresses.

The iCalendar feed URLs carry a secret token in the path. The app logs write `<token>` in its place,
and so does the nginx access log. uvicorn writes no access log of its own (`--no-access-log`), so
the token does not reach `docker logs` either.

When `SENTRY_DSN` is set, errors go to Sentry, with earlier warnings as context. Sentry Logs are
off. Query strings, the client IP, the referring page, email addresses, and feed tokens are removed
first, so `auth.log` and the nginx access log stay the only places that keep the IP.

If `DJANGO_LOGS_DIR` is not writable by UID 65532, the container still starts, prints
`WARNING: log files disabled`, and sends all log events to `docker logs`. To restore file logging,
fix ownership on the host logs directory with `ensure_permissions.sh` and restart the container.

Docker's `json-file` driver caps container stdout logs at `10m` per file with 3 rotated files in
`compose.yaml`.

## Schedule the Pretalx detect job

Run `import_pretalx_talks --detect-only` every 10 minutes from cron or a systemd timer to keep the
pending-changes queue current without mutating live talks:

```cron
*/10 * * * * cd /srv/conference-portal && /srv/conference-portal/.venv/bin/python manage.py \
    import_pretalx_talks --detect-only --event-slug=pyconde-pydata-2026 >> logs/detect.log 2>&1
```

Call the virtual environment's `python` binary directly so project dependencies load without a shell
profile. Redirect stdout and stderr to `logs/detect.log`. For the full detect-and-review workflow,
see [Pretalx sync](../reference/pretalx-sync.md#scheduling-periodic-checks).

## Rollback

If a new deploy fails its health check, `deploy-event` rolls back `.env` to the previous git SHA
automatically and confirms that the old container returns healthy. If a healthy deploy has a bug,
push a new tag pointing at the previous good commit. See [CI/CD rollback](ci-cd.md#rollback) for the
full steps and [Rollback and migrations](ci-cd.md#rollback-and-migrations) for restoring a
pre-deploy database dump.

## Fix host volume permissions

The Django container runs as UID 65532 (`nonroot`). If a host was initialized with the old UID 10000
or if volume permissions drift, run `ensure_permissions.sh` as root on the host:

```bash
sudo APP_DOMAIN=<target> DEPLOY_USER=<deploy-user> ./docker/ensure_permissions.sh
```

This command gives UID 65532 write access to media and log directories and gives `<deploy-user>`
write access (with Nginx read access) to the static cache directory. See
[Production deployment](index.md#ensure_permissionssh) for the full directory ownership table.
