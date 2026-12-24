#!/usr/bin/env bash
#
# Forced-command deploy script for the event sites (talks.pycon.de, videos.pydata-berlin.org, ...).
#
# Install on the server as /usr/local/bin/deploy-event (root-owned, mode 0755) and pin each
# target's CI public key to it in ~/.ssh/authorized_keys, baking the TARGET into the forced command:
#
#   command="/usr/local/bin/deploy-event talks.pycon.de",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA... ci-talks
#   command="/usr/local/bin/deploy-event videos.pydata-berlin.org",...                                                  ssh-ed25519 AAAA... ci-videos
#
# Because the target is fixed in the forced command, a leaked CI key can only ever deploy ITS OWN
# site. CI runs `ssh <user>@<host> "<git-sha>"`; that sha arrives in $SSH_ORIGINAL_COMMAND and is
# the only thing CI controls. This script ignores everything else the client might send.
#
# What it does, all from the SAME build so the static manifest always matches the assets:
#   1. validate the target (allowlist) and the tag (a git sha, nothing else)
#   2. pull the shared app image and the static-assets image at that tag, and check that CI really
#      built them from that commit
#   3. extract the assets and add them to the target's nginx cache dir, keeping the old ones, then
#      dump the database, since the new container applies its migrations on start
#   4. point the target's compose at the new tag and roll the container
#   5. health-check; roll back to the previous tag if it does not come up, and prune the superseded
#      assets only once the new build is confirmed to be serving
#
# It needs no sudo: the invoking user is in the `docker` group and owns each target's COMPOSE_DIR
# and STATIC_DIR. See docs/deployment/ci-cd.md for the one-time server setup.

set -euo pipefail

# ----- configuration ------------------------------------------------------------------
REGISTRY="ghcr.io/pioneershub"
APP_IMAGE="${REGISTRY}/conference-portal"
STATIC_IMAGE="${REGISTRY}/conference-portal-static"
# Max time to wait for the container to report healthy. Must comfortably exceed a cold start plus
# the entrypoint migrations; pairs with the compose healthcheck's start_period. The environment
# variable is a convenience for a manual run, like BACKUP_KEEP below.
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"
# Targets this script may deploy. Must match the GitHub allowlist in .github/workflows/deploy.yml.
ALLOWED_TARGETS=("talks.pycon.de" "videos.pydata-berlin.org")
# How many pre-deploy database dumps to keep per target, in <COMPOSE_DIR>/db-backups. The
# environment variable is a convenience for a manual run, like VERIFY_ATTESTATION below.
BACKUP_KEEP="${BACKUP_KEEP:-5}"
# Check each image's signed build provenance before deploying it. Needs the GitHub CLI and a token
# on the server: see docs/deployment/ci-cd.md. Without the check, the site runs whatever the tag
# points at. Set it to false here only for a server where that is acceptable. CI cannot change it:
# sshd passes no variables on from the client.
VERIFY_ATTESTATION="${VERIFY_ATTESTATION:-true}"
ATTESTATION_REPO="PioneersHub/conference-portal"
ATTESTATION_WORKFLOW="${ATTESTATION_REPO}/.github/workflows/deploy.yml"
# ---------------------------------------------------------------------------------------

log() { printf '>> %s\n' "$*"; }
die() { printf 'deploy-event: %s\n' "$*" >&2; exit 1; }

# CI does not install this script, so the workflow compares this line with the script of the commit it
# deploys and warns when the server has another version. It comes before everything that can stop the
# script, or a deploy refused here would look like an outdated script.
log "deploy-event $(sha256sum "${BASH_SOURCE[0]}" | cut -d' ' -f1)"

# 0 would make the prune below delete every dump, the new one included.
[[ "$BACKUP_KEEP" =~ ^[1-9][0-9]*$ ]] || die "BACKUP_KEEP must be a whole number of 1 or more"
[[ "$HEALTH_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || die "HEALTH_TIMEOUT must be a whole number of 1 or more"

# 1a. The target comes from the authorized_keys forced command, not the client, so it is trusted.
#     Validate it anyway in case the script is invoked by hand.
target="${1:-}"
[[ -n "$target" ]] || die "no target (set via authorized_keys forced command: deploy-event <target>)"
allowed=false
for t in "${ALLOWED_TARGETS[@]}"; do [[ "$t" == "$target" ]] && allowed=true; done
$allowed || die "target not allowed: ${target}"

# 1b. The tag is the only client-supplied value. Accept a full git sha and nothing else, so a leaked
#     key cannot point the deploy at an arbitrary image. The provenance check below compares it with
#     the commit the image was built from, and that needs all 40 characters.
tag="$(printf '%s' "${SSH_ORIGINAL_COMMAND:-}" | tr -d '[:space:]')"
[[ "$tag" =~ ^[0-9a-f]{40}$ ]] || die "invalid tag '${tag}' (expected a full git sha)"

# Per-target paths follow the standard server layout.
COMPOSE_DIR="${HOME}/${target}"
STATIC_DIR="/var/cache/${target}/staticfiles"
ENV_FILE="${COMPOSE_DIR}/.env"
BACKUP_DIR="${COMPOSE_DIR}/db-backups"
[[ -f "$ENV_FILE" ]] || die "env file not found: ${ENV_FILE}"
# The file holds every production secret, so only its owner may read it. The owner must be able to
# write it too: the new image tag goes in there.
env_mode="$(stat -c '%a' "$ENV_FILE")"
[[ "$env_mode" == 600 ]] || die "${ENV_FILE} has mode ${env_mode}; run: chmod 600 ${ENV_FILE}"

read_env_var() {
  local key="$1"
  local val
  val="$(sed -n "s/^${key}=//p" "$ENV_FILE" | head -n1 | tr -d '\r')"
  # Read it the way Docker Compose does: a quoted value ends at its closing quote, and an unquoted
  # one ends before a " #" comment, with trailing blanks dropped. Otherwise CONTAINER_PREFIX=x # note
  # would name a container "x # note-django".
  if [[ "$val" =~ ^\"([^\"]*)\" || "$val" =~ ^\'([^\']*)\' ]]; then
    val="${BASH_REMATCH[1]}"
  else
    val="${val%%[[:space:]]#*}"
    val="${val%"${val##*[![:space:]]}"}"
  fi
  printf '%s' "$val"
}

# Container name = CONTAINER_PREFIX-django (CONTAINER_PREFIX is the domain in each target's .env).
prefix="$(read_env_var CONTAINER_PREFIX)"
[[ -n "$prefix" ]] || prefix="$target"
container="${prefix}-django"

# Remember the currently-deployed tag so we can roll back on a failed health check.
prev_tag="$(read_env_var IMAGE_TAG)"

log "deploying ${target} -> ${tag} (previous: ${prev_tag:-none})"

tmp="$(mktemp -d)"
cid=""
# shellcheck disable=SC2329  # invoked indirectly via the EXIT trap below
cleanup() { [[ -z "$cid" ]] || docker rm -f "$cid" >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT

# 2. Pull both images at this exact tag.
docker pull "${APP_IMAGE}:${tag}"
docker pull "${STATIC_IMAGE}:${tag}"

# 2b. A registry tag is a promise about a name, not about the bytes: anything holding packages:write
#     on the repository can move it. The attestation is signed over the image digest and names the
#     workflow and the commit that produced it, so an image of another branch, an older commit or a
#     self-hosted runner is refused. It does not prove that somebody reviewed the commit.
verify_attestation() {
  local image="$1"
  local repo="${image%:*}"
  local digest
  # Take the digest recorded for this image's own repository. An image pulled from more than one
  # registry lists one digest per registry, and the first one may name a different repository.
  # The match is literal and anchored at the start, so a mirror whose path merely contains this
  # repository does not count. A locally built image has none, which the check below turns into a
  # clear error.
  digest="$(docker image inspect --format '{{join .RepoDigests "\n"}}' "${image}" \
    | awk -v prefix="${repo}@" 'index($0, prefix) == 1 { print; exit }' || true)"
  [[ -n "$digest" ]] || die "could not resolve a RepoDigest for ${image} in ${repo}"
  gh attestation verify "oci://${digest}" \
    --repo "$ATTESTATION_REPO" \
    --signer-workflow "$ATTESTATION_WORKFLOW" \
    --source-digest "$tag" \
    --deny-self-hosted-runners \
    --bundle-from-oci
}
if [[ "$VERIFY_ATTESTATION" == "false" ]]; then
  log "WARNING: VERIFY_ATTESTATION is off, so nothing shows who built ${tag}"
else
  command -v gh >/dev/null ||
    die "the gh CLI is needed to verify the build provenance; see docs/deployment/ci-cd.md"
  log "verifying build provenance of ${tag}"
  verify_attestation "${APP_IMAGE}:${tag}" || die "no valid provenance for ${APP_IMAGE}:${tag}"
  verify_attestation "${STATIC_IMAGE}:${tag}" || die "no valid provenance for ${STATIC_IMAGE}:${tag}"
fi

# 2c. This script changes only the image of the app. New PostgreSQL and Redis images, and any other
#     change to compose.yaml, reach the server only when someone copies that file, so say when the two
#     differ. Only a warning: a rollback to an older release always differs, and so does a hotfix that
#     cannot wait for a new database container. "::warning::" makes GitHub show it on the run page.
check_compose_file() {
  local released
  # Two containers are never open at once: this one is gone before the one for the static files.
  cid="$(docker create "${APP_IMAGE}:${tag}")"
  released="$(docker cp "${cid}:/app/compose.yaml" - 2>/dev/null | tar -xO 2>/dev/null)" || released=""
  docker rm -f "$cid" >/dev/null
  cid=""
  if [[ -z "$released" ]]; then
    log "${tag} holds no compose.yaml to compare with"
  elif [[ "$released" != "$(cat "${COMPOSE_DIR}/compose.yaml")" ]]; then
    printf '::warning::%s\n' "${target}: the compose.yaml on the server is not the one of ${tag}.\
 Copy it to the server when you can restart the database; see docs/deployment/ci-cd.md."
  fi
}
check_compose_file

# 3. Extract the collected static assets from the static image and add them to the target's nginx
#    cache dir. --chmod keeps files world-readable, so nginx can read them whichever user it
#    runs as, without trying to preserve the root ownership baked into the image.
#
#    Deliberately no --delete: the previous build's files stay until this one is known to be
#    healthy. Asset names are content-hashed, so both builds coexist happily, and a rollback in
#    step 5 still finds every file its own staticfiles.json names. Deleting up front would leave a
#    rolled-back site up but serving 404s for all of its CSS and JS. Step 5 prunes instead.
#
#    The static image holds files and no command, and "docker create" refuses an image without one.
#    "unused" stands in for it: the container is only copied from, never started.
cid="$(docker create "${STATIC_IMAGE}:${tag}" unused)"
docker cp "${cid}:/staticfiles/." "${tmp}/"
rsync -rlpt --chmod=D755,F644 "${tmp}/" "${STATIC_DIR}/"
log "synced $(find "${tmp}" -type f | wc -l | tr -d ' ') static files to ${STATIC_DIR}"

# 3b. Dump the database before the new container starts. Its entrypoint applies the new migrations,
#     and a rollback in step 5 only swaps the image back: the schema stays migrated. This dump is
#     the way back if the old code cannot run on it (see "Rollback and migrations" in ci-cd.md).
#     Same approach as docker/backup_db.sh, which is not installed on the server: write to a temp
#     file and keep it only if pg_dump succeeds. A failed dump stops the deploy before anything
#     changes.
#
#     A failed deploy rolls back to prev_tag but leaves the schema migrated, so a retry of the same
#     tag from the same prev_tag would dump the migrated schema. Enough retries would then prune the
#     one dump taken before the migration. The name records both tags, and a retry keeps the dump it
#     already has instead of taking a new one.
backup_db() {
  local db_container="${prefix}-postgres" final partial existing
  local running
  # A missing container is a first deploy: there is nothing to back up. A stopped one holds data,
  # and compose would start it and let the new image migrate it with no dump taken first.
  if ! running="$(docker inspect -f '{{ .State.Running }}' "$db_container" 2>/dev/null)"; then
    log "no ${db_container} container; skipping the pre-deploy backup (first deploy)"
    return 0
  fi
  [[ "$running" == "true" ]] ||
    die "${db_container} exists but is stopped; start it so the deploy can back it up first"
  # chmod as well as umask: an older deploy may have left the directory open to other accounts.
  (umask 077 && mkdir -p "$BACKUP_DIR")
  chmod 700 "$BACKUP_DIR"
  existing="$(find "$BACKUP_DIR" -maxdepth 1 -name "*-before-${tag}-from-${prev_tag:-none}.sql" \
    -print | sort | head -n1)"
  if [[ -n "$existing" ]]; then
    log "keeping ${existing}: it was taken before an earlier attempt at ${tag} migrated the database"
    return 0
  fi
  final="${BACKUP_DIR}/$(date +%Y-%m-%d_%H-%M-%S)-before-${tag}-from-${prev_tag:-none}.sql"
  partial="${final}.partial"
  # The dump holds attendee data, so only the deploy account may read it. The rows of the session
  # table stay out: each key in them is a working login. A restore therefore signs everyone out.
  # Single quotes: the variables are resolved inside the container.
  # shellcheck disable=SC2016
  if ! (umask 077 && docker exec "$db_container" \
      sh -c 'pg_dump --exclude-table-data=django_session -U "$POSTGRES_USER" "$POSTGRES_DB"' \
      > "$partial"); then
    rm -f "$partial"
    die "pre-deploy database backup failed; nothing was changed"
  fi
  mv "$partial" "$final"
  log "database backed up to ${final}"
  # Keep the newest BACKUP_KEEP dumps. Names start with a timestamp, so a name sort is a date sort.
  find "$BACKUP_DIR" -maxdepth 1 -name '*-before-*.sql' -print0 | sort -z \
    | head -z -n "-${BACKUP_KEEP}" | xargs -0 -r rm -f
}
backup_db

# 4. Point this target's compose at the new tag and roll the app container.
set_env_var() {
  local key="$1" val="$2"
  if grep -q "^${key}=" "$ENV_FILE"; then
    sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}
set_env_var IMAGE_NAME "$APP_IMAGE"
set_env_var IMAGE_TAG "$tag"

# Poll the container's own healthcheck (keys off the container name, no dependency on a host port)
# until it reports healthy or HEALTH_TIMEOUT elapses. Returns 0 if healthy.
wait_healthy() {
  local deadline=$(( SECONDS + HEALTH_TIMEOUT )) status
  while true; do
    status="$(docker inspect -f '{{ if .State.Health }}{{ .State.Health.Status }}{{ else }}none{{ end }}' "$container" 2>/dev/null || echo missing)"
    [[ "$status" == "healthy" ]] && return 0
    if (( SECONDS >= deadline )); then
      log "  ${container} not healthy after ${HEALTH_TIMEOUT}s (status=${status})"
      return 1
    fi
    sleep 3
  done
}

# Start the container at the tag .env names and wait until it is healthy. A failing `up` (a
# dependency that is not healthy, a daemon error) counts as a failed deploy like any other. Left to
# `set -e`, it would end the script with .env still naming the broken tag: no rollback now, and the
# next deploy would take that tag for the one to roll back to.
roll_container() {
  if ! docker compose up -d --no-build; then
    log "  docker compose could not start ${container}"
    return 1
  fi
  log "waiting for ${container} to become healthy (up to ${HEALTH_TIMEOUT}s)"
  wait_healthy
}

cd "$COMPOSE_DIR"

# 5. Health-check, and on failure roll back. Only roll back to a real previous sha (never to an
#    unpinned 'latest' or an empty tag), and re-verify the rollback so we never report success while
#    the site is actually down.
if roll_container; then
  log "deploy of ${tag} to ${target} is healthy"
  # Nothing serves the previous manifest any more, so the files it named can go. A rollback skips
  # this, leaving both builds in place until the next successful deploy prunes them.
  rsync -rlpt --delete --chmod=D755,F644 "${tmp}/" "${STATIC_DIR}/"
  log "pruned static assets that are not part of ${tag}"
  # Images are left alone. "docker image prune" works on the whole server, so it would delete the
  # untagged images of every other project on it, and it would skip ours, which are all tagged.
  exit 0
fi

if [[ "$prev_tag" =~ ^[0-9a-f]{7,40}$ && "$prev_tag" != "$tag" ]]; then
  log "deploy of ${tag} FAILED; rolling back ${target} to ${prev_tag}"
  set_env_var IMAGE_TAG "$prev_tag"
  if roll_container; then
    die "deploy of ${tag} failed; rolled back to ${prev_tag}, which is healthy"
  fi
  die "deploy of ${tag} failed AND rollback to ${prev_tag} is not healthy; ${target} may be DOWN"
fi
die "deploy of ${tag} to ${target} failed health check; no valid previous sha to roll back to"
