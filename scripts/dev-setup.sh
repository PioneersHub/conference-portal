#!/bin/bash

# Script name: dev-setup.sh
# Description: setup development environment

# Stop at the first error, instead of going on with half an environment.
set -euo pipefail

# shellcheck source=scripts/download.sh
source "$(dirname "${BASH_SOURCE[0]}")/download.sh"

# Default configuration (can be overridden by environment variables)
DEBUG="${DEBUG:-false}"
VENV_DIR="${VENV_DIR:-.venv}"
VENV_PYTHON="${VENV_DIR}/bin/python"
VENV_TAILWIND="${VENV_DIR}/bin/tailwindcss"
VENV_MAILPIT="${VENV_DIR}/bin/mailpit"
DJANGO_SUPERUSER_EMAIL="${DJANGO_SUPERUSER_EMAIL:-admin@example.com}"
DJANGO_SUPERUSER_PASSWORD="${DJANGO_SUPERUSER_PASSWORD:-admin}"
FAKE_DATA_COUNT="${FAKE_DATA_COUNT:-50}"
RUN_SERVER="${RUN_SERVER:-true}"
DJANGO_PORT="${DJANGO_PORT:-8000}"
SKIP_STEPS="${SKIP_STEPS:-}"
# Restore a production pg_dump (plain SQL) into a local Postgres container and run against it,
# e.g. RESTORE_BACKUP=path/to/postgres-backup.sql. Fake data is then off by default, so it does not
# mix with the real talks. DEV_POSTGRES=true reuses the container from an earlier restore without
# restoring again.
RESTORE_BACKUP="${RESTORE_BACKUP:-}"
DEV_POSTGRES="${DEV_POSTGRES:-false}"
DEV_DB_CONTAINER="${DEV_DB_CONTAINER:-conference-portal-dev-db}"
# Not 5432, so a Postgres already running on the laptop does not get in the way.
DEV_DB_PORT="${DEV_DB_PORT:-5433}"
# The image production runs, read from the compose file so the two cannot drift apart.
DEV_DB_IMAGE="${DEV_DB_IMAGE:-$(sed -nE 's/^ *image: ((.*\/)?postgres:.*)$/\1/p' docker/compose.yaml)}"
# The main user of the container. A dump assigns its tables to the accounts of the server it comes from;
# create_dump_owners adds those.
DEV_DB_USER="django_talks"
if [[ -n "$RESTORE_BACKUP" ]]; then
    DEV_POSTGRES=true
    GEN_FAKE_DATA="${GEN_FAKE_DATA:-false}"
fi
GEN_FAKE_DATA="${GEN_FAKE_DATA:-true}"
GEN_TEST_USERS="${GEN_TEST_USERS:-true}"
PRETALX_SYNC="${PRETALX_SYNC:-false}"
IMPORT_STREAMS="${IMPORT_STREAMS:-false}"
DOWNLOAD_FONT="${DOWNLOAD_FONT:-true}"
IMAGE_FORMAT="${IMAGE_FORMAT:-webp}"
NO_AVATARS="${NO_AVATARS:-false}"

# Colors for output
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# Output functions
log() {
    local msg="$1"
    echo -e "${GREEN}[INFO]${NC} ${msg}"
    return 0
}
warn() {
    local msg="$1"
    echo -e "${YELLOW}[WARN]${NC} ${msg}"
    return 0
}
error() {
    local msg="$1"
    echo -e "${RED}[ERROR]${NC} ${msg}" >&2
    exit 1
    # unreachable: exit terminates the process. Keeps shelldre:S7682 happy.
    return 1
}

# Helper to run Django shell with dedented input
run_django_shell() {
    "$VENV_PYTHON" -c "import sys, textwrap; sys.stdout.write(textwrap.dedent(sys.stdin.read()))" \
        | "$VENV_PYTHON" manage.py shell
    # The shell's own status, so the callers' "|| warn" can fire.
    return $?
}

# Detect operating system
detect_os() {
    local format="${1:-default}"
    local os=""

    # Use OSTYPE variable for initial detection
    case "$OSTYPE" in
    linux*) os="linux" ;;
    darwin*) os="darwin" ;;
    freebsd*) os="freebsd" ;;
    msys* | mingw*) os="windows" ;;
    cygwin*) os="windows" ;;
    *)
        # Fallback to uname if OSTYPE detection failed
        os=$(uname | tr '[:upper:]' '[:lower:]')
        case "$os" in
        linux*) os="linux" ;;
        darwin*) os="darwin" ;;
        freebsd*) os="freebsd" ;;
        msys* | mingw*) os="windows" ;;
        sunos*) os="solaris" ;;
        *) os="unknown" ;;
        esac
        ;;
    esac

    # Alternative format (like macos)
    if [[ "$format" == "alt" ]]; then
        case "$os" in
        darwin) os="macos" ;;
        linux) os="linux" ;;
        windows) os="win" ;;
        freebsd) os="fbsd" ;;
        *) ;;
        esac
    fi

    echo "$os"
    return 0
}

# Detect architecture
detect_arch() {
    local format="${1:-default}"
    local arch
    arch=$(uname -m)

    # Normalize architecture names based on format
    if [[ "$format" == "alt" ]]; then
        # Alternative format (like x64)
        case "$arch" in
        x86_64) arch="x64" ;;
        i686 | i386) arch="x86" ;;
        armv6* | armv7*) arch="arm" ;;
        aarch64 | arm64) arch="arm64" ;;
        *) ;;
        esac
    else
        # Default format (like amd64)
        case "$arch" in
        x86_64) arch="amd64" ;;
        i686 | i386) arch="386" ;;
        armv6* | armv7*) arch="arm" ;;
        aarch64 | arm64) arch="arm64" ;;
        *) ;;
        esac
    fi

    echo "$arch"
    return 0
}

# Detect platform
detect_platform() {
    # default: "linux-amd64", "darwin-arm64"
    # alt: "linux-x64", "macos-arm64"
    local format="${1:-default}"

    # Get OS and architecture with the same format
    local os arch
    os=$(detect_os "$format")
    arch=$(detect_arch "$format")

    # Return "os-arch"
    echo "$os-$arch"
    return 0
}

# Setup dependencies
setup_dependencies() {
    if [[ "$SKIP_STEPS" == *"deps"* ]]; then
        log "Skipping dependencies setup"
        return
    fi

    log "Setting up dependencies..."

    # Check if uv is already installed
    if command -v uv &>/dev/null; then
        log "uv is already installed."
        log "Current version: $(uv --version)"
    else
        log "uv is not installed. Installing now..."

        # The installer of one fixed release, which in turn checks the hash of the program it gets.
        local installer
        installer="$(mktemp -d)/uv-installer.sh"
        fetch_tool uv installer \
            "https://github.com/astral-sh/uv/releases/download/@VERSION@/uv-installer.sh" "$installer" \
            || error "Could not download uv. See https://docs.astral.sh/uv/getting-started/installation/"
        sh "$installer"
        rm -rf "$(dirname "$installer")"
        # Where the installer puts it. New terminals get this from the shell profile.
        export PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$PATH"

        # Verify installation
        if command -v uv &>/dev/null; then
            log "uv has been successfully installed."
            log "Current version: $(uv --version)"
        else
            error "uv installation failed."
        fi
    fi

    # Create virtual environment if needed
    if [[ ! -d "$VENV_DIR" ]]; then
        log "Creating virtual environment..."
        uv venv "$VENV_DIR"
    fi

    log "Syncing dependencies with uv..."
    local sync_groups=(--group dev --group test)
    # The Postgres driver lives in the prod group.
    if [[ "$DEV_POSTGRES" == "true" ]]; then
        sync_groups+=(--group prod)
    fi
    uv sync "${sync_groups[@]}"

    install_git_hooks

    if [[ ! -f "django-vars.env" ]]; then
        warn "django-vars.env file not found. Reading settings from environment variables..."
        export DJANGO_READ_VARS_FILE=False
    else
        log "Reading settings from django-vars.env file..."
        export DJANGO_READ_VARS_FILE=True
    fi
}

# Git takes its hooks from whatever branch is checked out when they live inside the work tree, so a
# pull request could run its own code on `git checkout`. `bd init` sets that up: it points git at
# .beads/hooks. Hooks belong in the .git directory, which no branch can change.
refuse_hooks_in_work_tree() {
    local hooks top git_dir
    # The folder may be missing: a branch can still add it.
    hooks="$(git rev-parse --path-format=absolute --git-path hooks)"
    top="$(git rev-parse --path-format=absolute --show-toplevel)"
    git_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
    case "$hooks/" in
        "$git_dir"/*) return 0 ;;
        "$top"/*)
            error "Git runs hooks from ${hooks}, which every branch can change. Run:
    git config --unset core.hooksPath
    bd hooks install    # only if you use beads
and then this script again."
            ;;
        *) ;; # Outside the work tree, where no branch reaches.
    esac
    return 0
}

# Install the pre-commit hook, unless the one in place runs both prek and beads: `prek install` would
# replace it with its own, without the beads part that `bd hooks install` adds.
install_git_hooks() {
    local hook
    refuse_hooks_in_work_tree
    hook="$(git rev-parse --git-path hooks/pre-commit)"
    if grep -qs "BEGIN BEADS INTEGRATION" "$hook" && grep -qs "hook-impl" "$hook"; then
        log "The pre-commit hook already runs prek and beads, leaving it as it is."
        return
    fi
    log "Installing pre-commit hooks..."
    "$VENV_DIR/bin/prek" install
}

# Wait until the dev Postgres container accepts connections. Over TCP on purpose: while it creates
# the database, the image runs a temporary server that listens on the Unix socket only, and a restore
# started against that one dies when it shuts down.
wait_for_dev_db() {
    local attempt
    for attempt in $(seq 1 30); do
        if docker exec "$DEV_DB_CONTAINER" pg_isready -q -h 127.0.0.1 -U "$DEV_DB_USER" -d "$DEV_DB_USER" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    error "Postgres in container ${DEV_DB_CONTAINER} did not become ready after ${attempt} seconds"
}

# Create the accounts that a dump gives its tables to. On a server the tables belong to an account of
# their own (docker/postgres/10-app-role.sh), whose name is up to that server's .env. Nobody signs in
# with them here, so they get no password.
create_dump_owners() {
    local dump="$1" owner
    # Only plain names: they go into an SQL command.
    { grep -E '^ALTER .* OWNER TO [A-Za-z0-9_]+;$' "$dump" || true; } \
        | sed -E 's/.* OWNER TO ([A-Za-z0-9_]+);$/\1/' | sort -u \
        | while read -r owner; do
            [[ "$owner" == "$DEV_DB_USER" ]] && continue
            echo "CREATE ROLE \"${owner}\";"
        done | docker exec -i "$DEV_DB_CONTAINER" \
            psql -q -v ON_ERROR_STOP=1 -U "$DEV_DB_USER" -d "$DEV_DB_USER"
    return $?
}

# Start (or restore) the dev Postgres container and point Django at it
setup_dev_postgres() {
    if [[ "$DEV_POSTGRES" != "true" ]]; then
        return 0
    fi

    command -v docker &>/dev/null || error "DEV_POSTGRES and RESTORE_BACKUP need Docker."
    docker info &>/dev/null || error "Docker is not running."

    if [[ -n "$RESTORE_BACKUP" ]]; then
        [[ -s "$RESTORE_BACKUP" ]] || error "Backup file is missing or empty: ${RESTORE_BACKUP}"
        [[ -n "$DEV_DB_IMAGE" ]] || error "Found no Postgres image in docker/compose.yaml. Set DEV_DB_IMAGE."

        # Restoring into a database that already has the tables would fail halfway, so start
        # from an empty container. Only the dev container is removed, never a named volume.
        if docker container inspect "$DEV_DB_CONTAINER" &>/dev/null; then
            warn "Replacing container ${DEV_DB_CONTAINER} and the data in it..."
            docker rm -f "$DEV_DB_CONTAINER" >/dev/null
        fi

        log "Starting ${DEV_DB_IMAGE} as ${DEV_DB_CONTAINER} on port ${DEV_DB_PORT}..."
        # Bound to 127.0.0.1 because the database holds real attendee data.
        docker run -d --name "$DEV_DB_CONTAINER" \
            -e POSTGRES_USER="$DEV_DB_USER" \
            -e POSTGRES_PASSWORD="$DEV_DB_USER" \
            -e POSTGRES_DB="$DEV_DB_USER" \
            -p "127.0.0.1:${DEV_DB_PORT}:5432" \
            "$DEV_DB_IMAGE" >/dev/null || error "Could not start the Postgres container"
        wait_for_dev_db

        log "Restoring ${RESTORE_BACKUP}..."
        create_dump_owners "$RESTORE_BACKUP" || error "Could not create the accounts the dump names"
        # psql inside the container, so its version matches the dump whatever is installed here.
        docker exec -i "$DEV_DB_CONTAINER" \
            psql -q -v ON_ERROR_STOP=1 -U "$DEV_DB_USER" -d "$DEV_DB_USER" <"$RESTORE_BACKUP" \
            >/dev/null || error "Restore failed"
    else
        docker container inspect "$DEV_DB_CONTAINER" &>/dev/null \
            || error "No container ${DEV_DB_CONTAINER}. Run once with RESTORE_BACKUP=<file>."
        log "Starting existing container ${DEV_DB_CONTAINER}..."
        docker start "$DEV_DB_CONTAINER" >/dev/null
        wait_for_dev_db
    fi

    # The OS environment wins over django-vars.env, so the committed SQLite setting stays.
    export DATABASE_URL="postgres://${DEV_DB_USER}:${DEV_DB_USER}@127.0.0.1:${DEV_DB_PORT}/${DEV_DB_USER}"
    log "Using Postgres at 127.0.0.1:${DEV_DB_PORT} (container ${DEV_DB_CONTAINER})"
    warn "This database holds real attendee data. Keep it on this machine."
    return 0
}

# Setup TailwindCSS
setup_tailwind() {
    if [[ "$SKIP_STEPS" == *"tailwind"* ]]; then
        log "Skipping TailwindCSS setup"
        return
    fi

    log "Setting up TailwindCSS..."

    # Download TailwindCSS if needed
    if [[ ! -f "$VENV_TAILWIND" ]]; then
        mkdir -p "$(dirname "$VENV_TAILWIND")"
        if command -v tailwindcss &>/dev/null; then
            TAILWIND_VERSION=$(tailwindcss --help 2>/dev/null | grep -m 1 -o "v[0-9]\+\.[0-9]\+\.[0-9]\+" || true)
            log "Found tailwindcss ${TAILWIND_VERSION:-unknown version} in PATH, creating symlink..."
            ln -sf "$(command -v tailwindcss)" "$VENV_TAILWIND"
        else
            log "Downloading TailwindCSS..."

            # Detect platform
            PLATFORM=$(detect_platform alt)
            log "Detected platform: $PLATFORM"

            fetch_tool tailwindcss "$PLATFORM" \
                "https://github.com/tailwindlabs/tailwindcss/releases/download/@VERSION@/tailwindcss-${PLATFORM}" \
                "$VENV_TAILWIND" || error "Could not download TailwindCSS."
            chmod +x "$VENV_TAILWIND"
        fi
    fi

    # Make sure folders exist
    mkdir -p assets/css static/css
}

# Setup mailpit
setup_mailpit() {
    if [[ "$SKIP_STEPS" == *"mailpit"* ]]; then
        log "Skipping Mailpit setup"
        return
    fi

    log "Setting up Mailpit..."

    # Download Mailpit if necessary
    if [[ ! -f "$VENV_MAILPIT" ]]; then
        mkdir -p "$(dirname "$VENV_MAILPIT")"
        if command -v mailpit &>/dev/null; then
            MAILPIT_VERSION=$(mailpit version)
            log "Found Mailpit ${MAILPIT_VERSION:-unknown version} in PATH, creating symlink..."
            ln -sf "$(command -v mailpit)" "$VENV_MAILPIT"
        else
            log "Downloading Mailpit..."

            # Detect platform
            PLATFORM=$(detect_platform)
            log "Detected platform: $PLATFORM"

            local archive="${VENV_MAILPIT}.tar.gz"
            fetch_tool mailpit "$PLATFORM" \
                "https://github.com/axllent/mailpit/releases/download/@VERSION@/mailpit-${PLATFORM}.tar.gz" \
                "$archive" || error "Could not download Mailpit."
            tar -xzf "$archive" -C "$VENV_DIR/bin" mailpit
            rm -f "$archive"
            chmod +x "$VENV_MAILPIT"
        fi
    fi
}

# Initialize Django
initialize_django() {
    if [[ "$SKIP_STEPS" == *"django"* ]]; then
        log "Skipping Django initialization"
        return
    fi

    log "Initializing Django..."

    # Migrations
    log "Running migrations..."
    "$VENV_PYTHON" manage.py makemigrations --no-header || error "Makemigrations failed"
    "$VENV_PYTHON" manage.py migrate

    # Create superuser
    log "Creating superuser..."
    export DJANGO_SUPERUSER_EMAIL
    export DJANGO_SUPERUSER_PASSWORD
    "$VENV_PYTHON" manage.py createsuperuser --noinput || warn "Superuser creation failed"

    # Create test users
    if [[ "$GEN_TEST_USERS" == "true" ]]; then
        log "Creating test users..."
        "$VENV_PYTHON" manage.py createuser --email=user1@example.com || warn "User1 creation failed"
        "$VENV_PYTHON" manage.py createuser --email=user2@example.com || warn "User2 creation failed"

        log "Creating staff moderator user (mod@example.com)..."
        run_django_shell <<'PYTHON' || warn "Staff moderator creation failed"
from users.models import CustomUser

# Rights at an event, not staff status: the events are added once the fake data exists.
email = 'mod@example.com'
if not CustomUser.objects.filter(email=email).exists():
    CustomUser.objects.create_user(email=email, is_active=True)
    print(f'Created staff moderator: {email}')
else:
    print(f'Staff moderator already exists: {email}')
PYTHON
    fi

    # Download Noto font
    if [[ "$DOWNLOAD_FONT" == "true" ]]; then
        log "Downloading Noto font..."
        ./scripts/fetch-card-font.sh "./assets/fonts/NotoSans.ttf" || warn "Failed to download the card font"
    fi

    # Generate test data if requested
    if [[ "$GEN_FAKE_DATA" == "true" ]]; then
        log "Creating sample events..."
		run_django_shell <<-'PYTHON' || warn "Failed to create default event"
            from events.models import Event

            # The past event is public and the current ones stay hidden, so a dev instance always
            # has one of each to test the login wall against.
            event_2025, created_2025 = Event.objects.get_or_create(
                slug='pyconde-pydata-2025',
                defaults={
                    'name': 'PyCon DE & PyData 2025',
                    'year': 2025,
                    'is_active': True,
                    'visibility': Event.Visibility.PUBLIC,
                    'pretalx_url': 'https://pretalx.com/pyconde-pydata-2025',
                    'main_website_url': 'https://2025.pycon.de',
                    'imprint_url': 'https://2025.pycon.de/imprint/',
                    'code_of_conduct_url': 'https://pioneershub.github.io/pyconde-conference/code-of-conduct/',
                    'privacy_policy_url': 'https://2025.pycon.de/privacy-policy/',
                    'validation_api_url': '',
                    'venue_url': 'https://www.darmstadtium.de',
                    'logo_svg_name': 'pyconde-pydata-logo',
                    'made_by_name': 'PyCon DE & PyData Team',
                    'made_by_url': 'https://2025.pycon.de/team',
                },
            )

            # The script is re-run against existing dev databases, where the event predates this
            # default, so flip it here too.
            if not created_2025 and event_2025.visibility != Event.Visibility.PUBLIC:
                event_2025.visibility = Event.Visibility.PUBLIC
                event_2025.save(update_fields=['visibility'])

            Event.objects.get_or_create(
                slug='pyconde-pydata-2026',
                defaults={
                    'name': 'PyCon DE & PyData 2026',
                    'year': 2026,
                    'is_active': True,
                    'pretalx_url': 'https://pretalx.com/pyconde-pydata-2026',
                    'main_website_url': 'https://2026.pycon.de',
                    'imprint_url': 'https://2026.pycon.de/imprint/',
                    'code_of_conduct_url': 'https://pioneershub.github.io/pyconde-conference/code-of-conduct/',
                    'privacy_policy_url': 'https://2026.pycon.de/privacy-policy/',
                    'validation_api_url': '',
                    'venue_url': 'https://www.darmstadtium.de',
                    'logo_svg_name': 'pyconde-pydata-logo',
                    'made_by_name': 'PyCon DE & PyData Team',
                    'made_by_url': 'https://2026.pycon.de/team',
                },
            )

            Event.objects.get_or_create(
                slug='pydata-berlin-2026',
                defaults={
                    'name': 'PyData Berlin 2026',
                    'year': 2026,
                    'is_active': True,
                    'pretalx_url': 'https://pretalx.com/berlin2026',
                    'main_website_url': 'https://berlin.pydata.org',
                    'code_of_conduct_url': 'https://pydata.org/code-of-conduct/',
                    'validation_api_url': '',
                    'venue_url': 'https://bcc-berlin.de',
                    'logo_svg_name': 'pydata-berlin-logo',
                    'made_by_name': 'PyData Berlin Team',
                    'made_by_url': 'https://pydata.org/berlin2026/team',
                },
            )

            print('Event ready')
		PYTHON

        log "Generating fake talks..."
        "$VENV_PYTHON" manage.py generate_fake_talks --count "$FAKE_DATA_COUNT" --event-slug pyconde-pydata-2025 --event-name "PyConDE & PyData 2025" --date "2025-04-23" || warn "Failed to generate fake data"
        "$VENV_PYTHON" manage.py generate_fake_talks --count "$FAKE_DATA_COUNT" --event-slug pyconde-pydata-2026 --event-name "PyConDE & PyData 2026" || warn "Failed to generate fake data"
        "$VENV_PYTHON" manage.py generate_fake_talks --count "$FAKE_DATA_COUNT" --event-slug pydata-berlin-2026 --event-name "PyData Berlin 2026" --date "2026-09-01" --rooms-plenary "Kuppelsaal" --rooms-talks "B05-B06,B07-B08,B09" --rooms-tutorials "B07-B08,B09" || warn "Failed to generate fake data"
    fi

    # Sync with Pretalx
    if [[ "$PRETALX_SYNC" == "true" ]]; then
        local pretalx_import_args=(--verbosity 3 --image-format "$IMAGE_FORMAT")

        if [[ "$NO_AVATARS" == "true" ]]; then
            pretalx_import_args+=(--no-avatars)
        fi

        # Ensure the default event exists before importing talks
        log "Creating default event..."
		run_django_shell <<-'PYTHON' || warn "Failed to create default event"
            from django.conf import settings
            from events.models import Event

            Event.objects.get_or_create(
                slug=settings.DEFAULT_EVENT,
                defaults={
                    'name': 'PyCon DE & PyData 2026',
                    'year': 2026,
                    'is_active': True,
                    'pretalx_url': 'https://pretalx.com/pyconde-pydata-2026',
                    'main_website_url': 'https://2026.pycon.de',
                    'imprint_url': 'https://2026.pycon.de/imprint/',
                    'code_of_conduct_url': 'https://pioneershub.github.io/pyconde-conference/code-of-conduct/',
                    'privacy_policy_url': 'https://2026.pycon.de/privacy-policy/',
                    'validation_api_url': '',
                    'venue_url': 'https://www.darmstadtium.de',
                    'logo_svg_name': 'pyconde-pydata-logo',
                    'made_by_name': 'PyCon DE & PyData Team',
                    'made_by_url': 'https://2026.pycon.de/team',
                },
            )

            print(f"Default event '{settings.DEFAULT_EVENT}' is ready")
		PYTHON

        # Import talks from Pretalx
        log "Syncing with Pretalx..."
        "$VENV_PYTHON" manage.py import_pretalx_talks "${pretalx_import_args[@]}" || warn "Failed to import talks from Pretalx"
    fi

    # Sync with Google Sheets
    if [[ "$IMPORT_STREAMS" == "true" ]]; then
        log "Importing streams from Google Sheets..."
        "$VENV_PYTHON" manage.py import_livestream_urls || warn "Failed to import livestreams from Google Sheets"
    fi

    if [[ "$GEN_TEST_USERS" == "true" ]]; then
        log "Assigning test users to a random event..."
		run_django_shell <<-'PYTHON' || warn "Failed to assign test users to events"
            import random

            from events.models import Event
            from users.models import CustomUser

            events = list(Event.objects.filter(is_active=True))
            if not events:
                raise SystemExit('No active events available to assign test users')

            for email in ('user1@example.com', 'user2@example.com', 'mod@example.com'):
                user = CustomUser.objects.filter(email=email).first()
                if user is None:
                    print(f'Skipping missing user {email}')
                    continue
                event = random.choice(events)
                user.events.add(event)
                if email == 'mod@example.com':
                    user.staff_events.add(event)
                    user.moderated_events.add(event)
                print(f'Assigned {email} to {event.slug}')
		PYTHON
    fi
}

# Start services
start_services() {
    log "Starting services..."

    # One trap for every background process: a second trap on EXIT replaces the first, which used to
    # leave the Tailwind watcher running after the script ended.
    BACKGROUND_JOBS=()
    # The odd expansion is for the bash 3.2 of macOS, where an empty array counts as unset.
    trap 'kill ${BACKGROUND_JOBS[@]+"${BACKGROUND_JOBS[@]}"} 2>/dev/null || true' EXIT

    # Only build TailwindCSS if not skipped
    if [[ "$SKIP_STEPS" != *"tailwind"* ]]; then
        if [[ "$DEBUG" == "true" ]]; then
            # Start TailwindCSS in background
            log "Starting TailwindCSS watcher..."
            "$VENV_TAILWIND" -i ./assets/css/input.css -o ./static/css/tailwind.min.css --watch &
            BACKGROUND_JOBS+=("$!")
        else
            log "Building minified TailwindCSS..."
            "$VENV_TAILWIND" -i ./assets/css/input.css -o ./static/css/tailwind.min.css --minify
        fi
    fi

    # Start Mailpit if not skipped
    if [[ "$SKIP_STEPS" != *"mailpit"* ]]; then
        log "Starting Mailpit..."
        # Mailpit's default SMTP port (1025) collides with apps like Proton Mail Bridge, which
        # holds 127.0.0.1:1025 (IPv4) and never speaks plaintext SMTP, so Django's login-code
        # emails hang until they time out. Bind a dedicated IPv4 SMTP port and point Django at
        # it. Override MAILPIT_SMTP_PORT / MAILPIT_UI_PORT in the environment if these are taken.
        MAILPIT_SMTP_PORT="${MAILPIT_SMTP_PORT:-1026}"
        MAILPIT_UI_PORT="${MAILPIT_UI_PORT:-8025}"
        # Both on 127.0.0.1: Mailpit asks for no login, and after a restore it can hold mail to real
        # attendees. On every interface, the whole Wi-Fi could read it.
        "$VENV_MAILPIT" --smtp "127.0.0.1:${MAILPIT_SMTP_PORT}" --listen "127.0.0.1:${MAILPIT_UI_PORT}" &
        BACKGROUND_JOBS+=("$!")

        # Point Django at this Mailpit. OS env wins over django-vars.env, so the committed
        # config (where EMAIL_PORT=1025 is correct for production) is left untouched.
        export EMAIL_HOST="${EMAIL_HOST:-127.0.0.1}"
        export EMAIL_PORT="${EMAIL_PORT:-$MAILPIT_SMTP_PORT}"
    fi

    # Start Django server if requested
    if [[ "$RUN_SERVER" == "true" ]]; then
        log "Starting Django development server..."
        "$VENV_PYTHON" manage.py runserver "${DJANGO_PORT}"
    else
        log "Setup complete (server not started)"
    fi
    return 0
}

# Collect static files
collect_static() {
    if [[ "$SKIP_STEPS" == *"collectstatic"* ]]; then
        log "Skipping static files collection"
        return 0
    fi
    log "Collecting static files..."
    "$VENV_PYTHON" manage.py collectstatic --noinput
    return 0
}

# Main execution flow
main() {
    log "Starting development environment setup..."
    setup_dependencies
    setup_dev_postgres
    setup_tailwind
    setup_mailpit
    initialize_django
    start_services
    collect_static
    return 0
}

# Run the script
main
