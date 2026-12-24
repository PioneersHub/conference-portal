#!/bin/bash
# Give the app a database account that is not a superuser, and make it the owner of the data.
#
# POSTGRES_USER is a superuser, and a superuser may run shell commands in the database container
# (COPY ... FROM PROGRAM) and read its files. The app needs none of that, so it signs in as
# APP_DB_USER, and a flaw in one of its queries stays a flaw in one query.
#
# The image runs this script once, when it creates an empty database. Run it by hand to move an older
# database to the separate account, and after you restore a dump that names other owners. Running it
# again changes nothing:
#
#   docker compose exec -T db bash /var/lib/postgres/initdb/10-app-role.sh
#
# Keep it executable. The folder is mounted read-only from the host.
set -euo pipefail

: "${POSTGRES_USER:?}" "${POSTGRES_DB:?}" "${APP_DB_USER:?}" "${APP_DB_PASSWORD:?}"
if [[ "$APP_DB_USER" == "$POSTGRES_USER" ]]; then
    echo "APP_DB_USER must not be POSTGRES_USER, which is a superuser" >&2
    exit 1
fi

# On standard input rather than as arguments, which other processes could read.
psql -q -v ON_ERROR_STOP=1 --no-psqlrc --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
\getenv app_user APP_DB_USER
\getenv app_password APP_DB_PASSWORD
\getenv db POSTGRES_DB
SELECT format('CREATE ROLE %I', :'app_user')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'app_user') \gexec
ALTER ROLE :"app_user" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'app_password';
ALTER DATABASE :"db" OWNER TO :"app_user";
-- The sequence of a table follows its table.
SELECT format('ALTER TABLE %I.%I OWNER TO %I', schemaname, tablename, :'app_user')
FROM pg_tables WHERE schemaname = 'public' AND tableowner <> :'app_user' \gexec
SQL
echo "The database ${POSTGRES_DB} belongs to ${APP_DB_USER}"
