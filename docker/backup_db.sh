#!/bin/bash
# Dump the Postgres database in $POSTGRES_CONTAINER to a timestamped .sql file in $BKP_DIR.
#
# BACKUP_KEEP says how many of the newest dumps to keep; older ones are deleted afterwards. It is
# required, because a dump holds the data of people who have deleted their account since. The same
# name and rule as the pre-deploy dumps in deploy/deploy-event.sh.
#
# Fails loudly instead of leaving a fake backup: a plain `... > file` truncates the output file
# before pg_dump runs, so a failed dump (DB down, wrong container, auth error) used to leave a
# 0-byte file and still exit 0. Here the required env vars are checked, the dump goes to a temp
# file, and that file is only promoted to the final name once pg_dump actually succeeds.
set -euo pipefail
# The dump holds attendee data, so only the user running the backup may read it.
umask 077

: "${POSTGRES_CONTAINER:?Set POSTGRES_CONTAINER to the running Postgres container name}"
: "${BKP_DIR:?Set BKP_DIR to the directory where backups should be written}"
: "${BACKUP_KEEP:?Set BACKUP_KEEP to the number of dumps to keep}"
# Checked before the dump, so a typo fails at once instead of after a dump it then cannot prune.
if [[ ! "${BACKUP_KEEP}" =~ ^[1-9][0-9]*$ ]]; then
    echo "BACKUP_KEEP must be a positive whole number, got '${BACKUP_KEEP}'." >&2
    exit 1
fi

mkdir -p "${BKP_DIR}"

timestamp="$(date +%Y-%m-%d_%H-%M-%S)"
final="${BKP_DIR}/${timestamp}-postgres-backup.sql"
tmp="${final}.partial"

# POSTGRES_USER / POSTGRES_DB are resolved inside the container, hence the single quotes. No -t:
# a TTY turns line endings into CRLF and mixes pg_dump's stderr into the dump file.
#
# The rows of the session table stay out: each key in them is a working login. A restore therefore
# signs everyone out.
# shellcheck disable=SC2016
if ! docker exec "${POSTGRES_CONTAINER}" \
    sh -c 'pg_dump --exclude-table-data=django_session -U "$POSTGRES_USER" "$POSTGRES_DB"' \
    > "${tmp}"; then
    rm -f "${tmp}"
    echo "pg_dump failed; no backup written." >&2
    exit 1
fi

mv "${tmp}" "${final}"
echo "Backup written to ${final}"

# Only after a successful dump, so a failing cron job never deletes the backups it cannot replace.
# Names start with a timestamp, so a name sort is a date sort.
find "${BKP_DIR}" -maxdepth 1 -name '*-postgres-backup.sql' -print0 | sort -z \
    | head -z -n "-${BACKUP_KEEP}" | xargs -0 -r rm -f --
