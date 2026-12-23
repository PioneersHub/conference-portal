#!/bin/bash
set -euo pipefail

# Run as root in the host
if [[ "$(id -u)" -ne 0 ]]; then
    echo "This script must be run as root" >&2
    exit 1
fi

# The site's domain, which names its directories below. Required: with a default, forgetting it
# would create and fix directories no site uses, and still report success.
APP_DOMAIN="${APP_DOMAIN:-}"
if [[ -z "${APP_DOMAIN}" ]]; then
    echo "Set APP_DOMAIN to the domain of the site, for example talks.pycon.de" >&2
    exit 1
fi

# Directories (can be overridden via env)
MEDIA_DIR="${MEDIA_DIR:-/var/opt/${APP_DOMAIN}/media/}"
LOGS_DIR="${LOGS_DIR:-/var/log/${APP_DOMAIN}/}"
STATIC_DIR="${STATIC_DIR:-/var/cache/${APP_DOMAIN}/staticfiles/}"

# The group nginx runs as, taken from the nginx or www-data user unless it is set. There is no
# fallback number: with the wrong group nginx cannot read the media files, and nothing here would
# say so.
NGINX_GID="${NGINX_GID:-}"
if [[ -z "${NGINX_GID}" ]]; then
    for _u in nginx www-data; do
        if id "$_u" >/dev/null 2>&1; then
            NGINX_GID="$(id -g "$_u")"
            break
        fi
    done
fi
if [[ -z "${NGINX_GID}" ]]; then
    echo "Found no nginx or www-data user: set NGINX_GID to the group nginx runs as" >&2
    exit 1
fi

# UIDs/GIDs (can be overridden via env)
DJANGO_UID="${DJANGO_UID:-65532}"
DJANGO_GID="${DJANGO_GID:-65532}"

# The account that runs deploy-event. It writes the static files without sudo, so it must own
# them. Defaults to whoever called sudo, which is right when the deploy account runs this script.
DEPLOY_USER="${DEPLOY_USER:-${SUDO_USER:-}}"
if [[ -z "${DEPLOY_USER}" || "${DEPLOY_USER}" == "root" ]]; then
    echo "Set DEPLOY_USER to the account that runs deploy-event (it owns the static files)" >&2
    exit 1
fi
id "${DEPLOY_USER}" >/dev/null || { echo "No such user: ${DEPLOY_USER}" >&2; exit 1; }

# Static files: the deploy account writes them, nginx reads them, and the app container never
# mounts them (the manifest it needs is baked into the image). The owner and modes match what
# deploy-event's rsync (--chmod=D755,F644) sets, so running this script does not break the next
# deploy. Making nginx the owner, as this script used to, left the deploy account unable to write.
#
# The modes come before the owner. Files that only their owner, nginx, can read would otherwise be
# unreadable to it between the two steps, and a live site would lose its CSS and JS for a moment.
#
# One command per line, here and below, rather than a chain of "&&": `set -e` ignores a failure
# inside such a chain, so a chown that failed went on to the next directory and still exited 0.
mkdir -p "${STATIC_DIR}"
find "${STATIC_DIR}" -type d -print0 | xargs -0 chmod 755
find "${STATIC_DIR}" -type f -print0 | xargs -0 -r chmod 644
chown -R "${DEPLOY_USER}:${NGINX_GID}" "${STATIC_DIR}"

# Media: Django needs read and write. Nginx needs read only. Directories and files get their modes
# separately: a recursive chmod 640 first would take the execute bit off every directory until the
# next line put it back, and a live site cannot read or write through a directory without it.
# DEFAULT_EVENT is optional: pre-create its talk_images subdir only when set. Without this
# default the script aborts under `set -u` when the documented invocation does not export it.
DEFAULT_EVENT="${DEFAULT_EVENT:-}"
MEDIA_TALK_IMAGES="${MEDIA_DIR%/}/talk_images"
if [[ -n "${DEFAULT_EVENT}" ]]; then
    MEDIA_TALK_IMAGES="${MEDIA_TALK_IMAGES}/${DEFAULT_EVENT}"
fi
mkdir -p "${MEDIA_TALK_IMAGES}"
chown -R "${DJANGO_UID}:${NGINX_GID}" "${MEDIA_DIR}"
find "${MEDIA_DIR}" -type d -print0 | xargs -0 chmod 2750
find "${MEDIA_DIR}" -type f -print0 | xargs -0 -r chmod 640

# Logs: Django needs read and write
mkdir -p "${LOGS_DIR}"
chown -R "${DJANGO_UID}:${DJANGO_GID}" "${LOGS_DIR}"
find "${LOGS_DIR}" -type d -print0 | xargs -0 chmod 700
find "${LOGS_DIR}" -type f -print0 | xargs -0 -r chmod 600

# Show the result, so that a typo in the domain or an unexpected nginx group is easy to spot.
echo "Permissions set for ${APP_DOMAIN}:"
ls -ld "${STATIC_DIR}" "${MEDIA_DIR}" "${LOGS_DIR}"
