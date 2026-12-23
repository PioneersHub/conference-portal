# Conference Portal

A Django application that runs the attendee and volunteer side of conference events such as
[PyCon DE](https://pycon.de/) and [PyData Berlin](https://berlin.pydata.org/). It publishes talks
and schedules, hosts live streams and Q&A, and plans which volunteer staffs which talk or shift.

📖 **Full documentation:** <https://pioneershub.github.io/conference-portal/>

## Features

- Multi-event support: one instance serves many conferences, each with its own branding, talks, and
  users.
- Event visibility: each event is hidden, shows only its schedule, or is fully public. Q&A has its
  own mode per event.
- Talks: import from [Pretalx], browse by room, track, and date, and search the full text (with
  whole-word and case-sensitive matching).
- Schedule: a grid by room and time slot, and a single-column agenda on phones.
- Ratings: attendees rate talks from 1 to 5 stars. Only admins see the optional comments.
- Q&A: attendees ask questions and vote on them. Moderators approve, reject, or mark them as
  answered.
- Saved talks: attendees bookmark talks for later, and mark the ones they attend.
- Live streaming: Vimeo and YouTube streams per room, with automatic provider detection.
- Staffing: each event defines volunteer roles (session chair, timekeeper, and others) for talks and
  for shifts at stations such as the reception. Volunteers declare when they are free and rank the
  duties they want. An automatic allocation on [OR-Tools] CP-SAT turns those answers into a plan
  that an admin previews, applies, and locks.
- Rights per event: volunteer, moderate the Q&A, or edit talks, for one event only. They come from
  an admin, from the ticket, or from Discord roles, with a table per event for what each role may
  do.
- Social cards: generated talk images with speaker avatars for social media.
- Passwordless login: attendees sign in with a code sent by email. The ticket check fills in their
  name and ticket ID.
- Discord OAuth: optional login through Discord, with role-based access control.
- Translations: English, German, Spanish, and Brazilian Portuguese, with a language switcher and a
  per-user language preference.
- Responsive layout: a bottom tab bar on phones, and a dark mode with [Tailwind CSS] v4.
- HTMX: the dashboard, ratings, Q&A votes, and the staffing grid update without full page reloads.
- Structured logging: JSON logs with rotating file handlers. Email addresses are hashed in logs.
- Health checks: the `/ht/` endpoint for monitoring.

## Tech stack

| Layer        | Technology                                             |
| ------------ | ------------------------------------------------------ |
| Language     | [Python] 3.14                                          |
| Framework    | [Django] 6                                             |
| ASGI server  | [uvicorn], several worker processes                    |
| Auth         | [django-allauth] (email codes + Discord OAuth)         |
| Frontend     | [Tailwind CSS] v4, [HTMX]                              |
| Database     | SQLite (dev), [PostgreSQL] 18 (prod)                   |
| Cache        | LocMem (dev), Redis 8 (prod)                           |
| Email        | [Mailpit] (dev), [Mailgun] (prod) via [django-anymail] |
| Logging      | [structlog] + [django-structlog]                       |
| Talks import | [Pretalx] REST API (small in-repo `httpx2` client)     |
| Staffing     | [OR-Tools] CP-SAT solver for the volunteer allocation  |
| Video        | Vimeo API, YouTube embeds                              |
| Deployment   | [Docker] multi-stage build, [Nginx], Let's Encrypt     |
| Package mgr  | [uv]                                                   |

## Project structure

```
conference-portal/
├── event_talks/            # Django project: settings, URLs, ASGI/WSGI
├── events/                 # Event branding, announcements, social-card templates, PWA manifest
├── talks/                  # Talks, speakers, rooms, ratings, Q&A, notes, kiosk, QR, Open Spaces
│   ├── management/commands/  # import_pretalx_talks, import_livestream_urls,
│   │                         # update_video_links, update_youtube_links,
│   │                         # generate_fake_talks
│   ├── templatetags/         # highlight, ratings, schedule, SVG, time filters
│   └── tests/
├── staffing/               # Volunteer roles, stations, shifts, check-in, swaps, allocation
│   └── management/commands/  # allocate_staff, send_staffing_reminders
├── users/                  # Custom user model, passwordless login, ticket details, Discord adapter
│   └── management/commands/  # createuser
├── utils/                  # Email hashing, URL helpers
├── templates/              # Django templates (base, home, talks, staffing, users, account)
├── locale/                 # Translation catalogs (de, es, pt_BR)
├── assets/                 # Tailwind CSS source (css/input.css) and inline SVG icons (svg/)
├── scripts/                # Project automation scripts (including dev-setup.sh)
├── static/                 # Compiled CSS/JS and per-event images
├── docker/                 # Dockerfile, compose.yaml, entrypoint, backup scripts
├── deploy/nginx/           # Example Nginx config with rate limiting and caching
├── docs/                   # Documentation site (Zensical)
├── .devcontainer/          # VS Code Dev Container / GitHub Codespaces
├── django-vars.env         # Environment variables (template)
└── pyproject.toml          # Dependencies and tool configuration
```

## Configuration

All settings are controlled through environment variables. The file `django-vars.env` lists every
variable with its default value. Set `DJANGO_READ_VARS_FILE=true` to load values from that file, or
export them as environment variables.

Key variables:

| Variable                    | Description                          | Default                |
| --------------------------- | ------------------------------------ | ---------------------- |
| `DJANGO_DEBUG`              | Enable debug mode                    | `True`                 |
| `DATABASE_URL`              | Database connection string           | `sqlite:///db.sqlite3` |
| `DEFAULT_EVENT`             | Active event slug                    | `pyconde-pydata-2026`  |
| `DJANGO_SECRET_KEY`         | Secret key (change in production)    | insecure default       |
| `DJANGO_ALLOWED_HOSTS`      | Comma-separated allowed hosts        | `localhost,127.0.0.1`  |
| `EMAIL_HOST` / `EMAIL_PORT` | SMTP server for dev (Mailpit)        | `localhost:1025`       |
| `MAILGUN_API_KEY`           | Mailgun API key for production email | empty                  |
| `PRETALX_API_TOKEN`         | Pretalx API token for talk imports   | empty                  |
| `VIMEO_ACCESS_TOKEN`        | Vimeo token for video link updates   | empty                  |
| `DISCORD_CLIENT_ID`         | Discord OAuth client ID              | empty                  |
| `DISCORD_GUILD_ID`          | Discord server ID for role checks    | empty                  |

See `django-vars.env` for the full list, including Discord roles, logging, security cookies,
livestream sheet IDs, and feature flags.

## Development

### Quick start

The fastest way to get a running development environment is to open the project in a
[Dev Container](https://containers.dev/) (VS Code or GitHub Codespaces). The container runs
`dev-setup.sh` automatically after creation.

To set up locally instead, run:

```bash
RUN_SERVER=true PRETALX_SYNC=false IMPORT_STREAMS=false GEN_FAKE_DATA=true \
  scripts/dev-setup.sh
```

This script will:

1. Install [uv] (if not present) and create a `.venv` virtual environment
2. Install all Python dependencies
3. Download [Tailwind CSS] standalone and start the watcher
4. Download the Noto Sans font (used for social card generation)
5. Run database migrations
6. Create test users: `user1@example.com`, `user2@example.com`, and `admin@example.com`
7. Generate fake talks, rooms, speakers, and streaming data
8. Start [Mailpit] on port **8025** (for email testing)
9. Start the Django development server on port **8000**

### Authentication in development

Regular users log in with email codes (passwordless):

1. Open http://127.0.0.1:8000
2. Enter `user1@example.com` or `user2@example.com`
3. Open http://localhost:8025 (Mailpit) and copy the login code
4. Paste the code into the form

Admin users can also log in with a password:

1. Open http://127.0.0.1:8000/admin/
2. Email: `admin@example.com`, password: `admin`

### Management commands

```bash
# Import talks from Pretalx
uv run python manage.py import_pretalx_talks \
  --pretalx-event-url https://pretalx.com/my-event/ \
  --event-slug my-event \
  --api-token TOKEN

# Import livestream URLs from a Google Sheet
uv run python manage.py import_livestream_urls \
  --livestreams-sheet-id SHEET_ID \
  --livestreams-worksheet-name Sheet1

# Update video links from Vimeo
uv run python manage.py update_video_links \
  --vimeo-access-token TOKEN \
  --vimeo-project-ids 123,456

# Update video links from a JSON map of Pretalx codes to YouTube IDs
uv run python manage.py update_youtube_links map.json

# Plan the volunteer staffing of an event (add --apply to assign the plan at once)
uv run python manage.py allocate_staff --event my-event

# Create a regular user (no password, signs in with an email code)
uv run python manage.py createuser --email user@example.com

# Generate fake talks, volunteers, and stations for development
uv run python manage.py generate_fake_talks
```

All import commands support `--dry-run` to preview changes without writing to the database.

## Testing

The project uses [pytest] with random test ordering and coverage reports:

```bash
uv run pytest
```

Coverage output is written to the terminal and to `lcov.info` (LCOV format). The test suite covers
models, views, admin, management commands, template tags, validators, and utilities.

## Code quality

```bash
# Linting
uv run ruff check .

# Formatting
uv run ruff format .

# Type checking
zuban check

# Template linting
uv run djlint templates/ --lint

# Security scanning
uv run bandit -r . -c pyproject.toml
```

Tools are configured in `pyproject.toml`:

- **ruff** - linting and formatting (100-char line length, Python 3.14, all rules enabled)
- **zuban (mypy)** - strict mode with django-stubs
- **djlint** - Django template linting
- **bandit** - security analysis
- **coverage** - omits migrations, settings, and ASGI/WSGI files

## Deployment

The `docker/` directory contains everything needed for a production deployment with Docker,
PostgreSQL, and Nginx.

### Build

```bash
cd docker
docker buildx bake --allow=fs.read=..
```

This builds two targets:

1. **django**: multi-stage image built on [Chainguard's](https://www.chainguard.dev/) hardened,
   minimal `wolfi-base` (no shell tooling like `curl`/`vim`; Python comes from Wolfi's `apk`
   package, not a download). Runs as a non-root user (UID 65532), with a pure-Python health check on
   `/ht/` and uvicorn as the ASGI server, with `WEB_CONCURRENCY` worker processes
2. **staticfiles**: exports compiled static files to `docker/staticfiles/` for serving with Nginx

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

> [!IMPORTANT] The container's Django user changed from UID **10000** to **65532** (Chainguard's
> nonroot convention). On a server that was set up before this change, the mounted media and log
> volumes are still owned by 10000, so the new container cannot write to them. Re-run
> `ensure_permissions.sh` (its defaults are now 65532) **before or with** the deploy to re-own them:
> `sudo APP_DOMAIN=<target> DEPLOY_USER=<deploy-user> ./docker/ensure_permissions.sh`. (The UID is
> set in `docker/Dockerfile` and mirrored in `ensure_permissions.sh`; there is no security
> difference between 10000 and 65532, so re-owning to 65532 is simplest.)

### Nginx

An example Nginx configuration is in `deploy/nginx/talks.example.com`. It includes:

- SSL with Let's Encrypt (Certbot)
- Headers for the files nginx serves itself (`nosniff`, a sandbox CSP for uploads). Django sets the
  security headers of the pages (CSP, HSTS, X-Frame-Options).
- Gzip compression
- Rate limiting (30 req/s per IP, with burst allowances)
- Static file caching (30 days)

```bash
sudo cp deploy/nginx/talks.example.com /etc/nginx/sites-available/${APP_DOMAIN}
sudo ln -s /etc/nginx/sites-available/${APP_DOMAIN} /etc/nginx/sites-enabled/
sudo certbot --nginx -d ${APP_DOMAIN}
sudo systemctl reload nginx
```

### Database backup

```bash
./docker/backup_db.sh
```

## License

[MIT](LICENSE)

[django]: https://www.djangoproject.com/
[django-allauth]: https://docs.allauth.org/
[django-anymail]: https://anymail.dev/
[django-structlog]: https://django-structlog.readthedocs.io/
[docker]: https://www.docker.com/
[htmx]: https://htmx.org/
[mailgun]: https://www.mailgun.com/
[mailpit]: https://mailpit.axllent.org
[nginx]: https://nginx.org/
[or-tools]: https://developers.google.com/optimization
[postgresql]: https://www.postgresql.org/
[pretalx]: https://pretalx.com/
[pytest]: https://docs.pytest.org/
[python]: https://www.python.org/
[structlog]: https://www.structlog.org/
[tailwind css]: https://tailwindcss.com/
[uv]: https://docs.astral.sh/uv
[uvicorn]: https://www.uvicorn.org/
