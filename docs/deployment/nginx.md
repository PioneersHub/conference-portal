---
icon: lucide/globe
---

# Nginx

Nginx sits in front of the Django container (uvicorn). It terminates TLS, serves the static and
media files straight from disk, blocks obvious scanner traffic before it ever reaches Django, and
proxies everything else to uvicorn. The example virtual host lives at
[`deploy/nginx/talks.example.com`](https://github.com/PioneersHub/conference-portal/blob/main/deploy/nginx/talks.example.com).
Copy it per site and substitute the domain. The file
[`deploy/nginx/default`](https://github.com/PioneersHub/conference-portal/blob/main/deploy/nginx/default)
next to it drops requests for unknown host names.

## What the config does

### Upstream and proxy

uvicorn is reached through a named upstream pointing at the container's published port:

```nginx
upstream django_talks_app {
    server 127.0.0.1:8000;
}
```

The upstream keeps up to 16 idle connections open (`keepalive 16`) and drops them after 4 seconds,
before uvicorn's own 5-second idle timeout closes them. The catch-all `location /` proxies over
HTTP/1.1 with an empty `Connection` header, so nginx reuses those connections. The app has no
WebSocket endpoints, so nginx passes no `Upgrade` header. It forwards `Host`, `X-Real-IP`,
`X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`, sets generous proxy buffers, and
uses 60-second connect/send/read timeouts.

!!! note "Bind only to localhost"

    `compose.yaml` publishes uvicorn on `127.0.0.1:8000`, so the app is only reachable from Nginx on the
    same host. If you co-locate a second site, set `DJANGO_HOST_PORT` in its `.env` to a free port and
    point its upstream here at that port.

### TLS and Let's Encrypt

The HTTP server block (port 80) does nothing but redirect to HTTPS. The HTTPS block listens on 443
with `http2 on` and loads a Certbot-managed certificate:

```nginx
ssl_certificate /etc/letsencrypt/live/talks.example.com/fullchain.pem;
ssl_certificate_key /etc/letsencrypt/live/talks.example.com/privkey.pem;
include /etc/letsencrypt/options-ssl-nginx.conf;
ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;
```

The cipher suite and protocol options come from Certbot's `options-ssl-nginx.conf`, so they stay up
to date with the Certbot package rather than being hand-maintained here.

### Security headers

Django sets the browser-hardening headers on every page it serves: `X-Frame-Options: DENY`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Cross-Origin-Opener-Policy`, and HSTS (from
`SECURE_HSTS_SECONDS`, `SECURE_HSTS_INCLUDE_SUBDOMAINS`, and `SECURE_HSTS_PRELOAD`). nginx does not
add them to proxied responses, because a second copy of a header with another value is ambiguous to
the browser.

nginx sets headers only on the files it serves itself:

- `/static/`: `X-Content-Type-Options: nosniff` and `Referrer-Policy`.
- `/media/`: the same two, plus `Content-Security-Policy: default-src 'none'; ...; sandbox`, so an
    uploaded file that opens as a document cannot run script on the site's origin.

Both use `always`, so a 404 for a missing file carries them too.

The **Content-Security-Policy** for pages comes from Django (`SECURE_CSP` in
`event_talks/settings.py`), not from nginx, because each response needs its own nonce. It allows
`'self'` plus the Vimeo, YouTube, and related CDN hosts that the embedded video players need, and
`speech.phont.ai` in frames for the talk transcriptions. It also allows `challenges.cloudflare.com`
in scripts and frames for the Cloudflare Turnstile check on the sign-in and Q&A forms. Without that
host the widget cannot load, no token is sent, and every sign-in code request and question is
rejected. `script-src` has neither `'unsafe-inline'` nor `'unsafe-eval'`: an inline script runs only
with the nonce.

!!! warning "nginx does not inherit headers into a location that sets its own"

    Once a `location` block has an `add_header`, the server-level ones no longer apply to it. That is
    why the `/static/` and `/media/` blocks list their headers in full. If you add a header at the
    server level, add it inside those blocks too.

### Rate limiting and connection caps

nginx limits the requests per second and the requests in flight for each client. A client is one
IPv4 address or one IPv6 /64 network, because an ordinary IPv6 connection owns a whole /64 and could
use a new address for each request. The zones are defined in the `http{}` context (they must live
there, not inside `server{}`):

| Requests for             | Zones                 | Per second | Burst         | In flight |
| ------------------------ | --------------------- | ---------- | ------------- | --------- |
| Pages                    | `pages`, `pages_conn` | 30         | 10, delayed   | 100       |
| Pages, from the venue    | `venue`, `venue_conn` | 300        | 300, delayed  | 500       |
| `/static/` and `/media/` | `files`, `files_conn` | 300        | 600, no delay | 500       |

A page load fetches many assets, and the speaker page shows a photo per speaker, well over a hundred
at once. nginx sends these files from disk, so they have zones of their own and do not use up the
allowance for the pages. Over HTTP/2, nginx counts each request in flight, not each TCP connection,
so one browser loading a page already uses several. Requests over a limit get a `429`.

#### Before the event: enter the venue's address

About 2000 attendees share the public address of the venue's Wi-Fi. With the normal limits, one busy
laptop, or 300 open question lists that reload every 10 seconds, would lock everybody else out. Ask
the venue for its public IPv4 address, and its IPv6 network if it has one, and enter both in the
`geo` block at the top of the file:

```nginx
geo $at_venue {
    default 0;
    203.0.113.10 1;
    2001:db8:1:2::/64 1;
}
```

Then run `sudo nginx -t && sudo systemctl reload nginx`. Remove the lines after the event. The
numbers for the venue are a starting point: measure what your server can handle.

### Blocking scanner traffic early

These checks run before any proxying, so blocked requests never reach Django (where even a 404 runs
auth middleware and a DB session lookup):

- Requests with an empty `User-Agent` get `444` (connection closed with no response). Real browsers
    and the Let's Encrypt ACME client always send one.
- Probe file extensions the app never serves (`.php`, `.env`, `.git`, `.sql`, `.bak`, `.yml`, ...)
    return `444`.
- Common exploit paths (WordPress, phpMyAdmin, VCS metadata, debug panels, `cgi-bin`, ...) return
    `444`. Django admin lives at `/admin/`, which none of these patterns match. Each name must end
    at a `/`, a `.`, or the end of the path. A path that only starts with one of the names, such as
    an event slug `sqlday`, still reaches Django.

The static and media locations use the `^~` prefix match so legitimate asset URLs win over the regex
exploit-path patterns and are never tested against them.

### Access log without secrets

Both server blocks write the access log in the `talks_masked` format. It is the standard `combined`
format with two changes:

- `<token>` stands for the secret token in the iCalendar feed URLs (`/talks/saved/feed/{token}.ics`
    and `/staffing/calendar/{token}.ics`). Calendar clients cannot log in, so these URLs carry the
    token in the path.
- `<query>` stands for every query string, in the request and in the referrer. It can hold the code
    of a Discord sign-in, or the name of a person someone searched for in the admin.

The `log_format` and its `map` blocks live in the `http{}` context, next to the rate-limit zones.

The nginx error log cannot be masked this way. It shows the full request line when the upstream
fails or a limit is reached. Restrict who can read `/var/log/nginx/` and keep the error log for a
short time only.

### Compression

Gzip is on with `gzip_vary`, level 6, a 1000-byte minimum, and an explicit `gzip_types` list
covering CSS, JavaScript, JSON, SVG, XML, and font types. (Images and the already-minified video
embeds are not re-compressed.)

### Body size limit

```nginx
client_max_body_size 10m;
```

Talk images are uploaded through the Django admin and routinely exceed Nginx's 1 MB default, which
would otherwise reject them with an opaque `413` before reaching Django.

## How static files are served

Static files are served by Nginx directly from disk, not by Django:

```nginx
location ^~ /static/ {
    limit_conn files_conn 500;
    limit_req zone=files burst=600 nodelay;
    alias /var/cache/talks.example.com/staticfiles/;
    expires 30d;
    add_header Cache-Control "public, max-age=2592000, immutable";
    ...
}
```

The `alias` points at the per-target static cache directory that `ensure_permissions.sh` creates and
the deploy populates (see [Production deployment](index.md) and [CI/CD](ci-cd.md)). Assets are sent
with a 30-day expiry and `Cache-Control: public, max-age=2592000, immutable`. The `immutable` flag
is safe because every asset is content-hashed by `ManifestStaticFilesStorage`: a changed file gets a
new name, so caches never need to revalidate.

Media files are served from `/var/opt/talks.example.com/media/` with a matching 30-day expiry. The
app container can write to this folder, so nginx does not follow symbolic links in it
(`disable_symlinks`).

## Install steps

The example config is a complete virtual host. Install it per site:

```bash
sudo cp deploy/nginx/default /etc/nginx/sites-available/default
sudo cp deploy/nginx/talks.example.com /etc/nginx/sites-available/${APP_DOMAIN}
sudo ln -s /etc/nginx/sites-available/${APP_DOMAIN} /etc/nginx/sites-enabled/
sudo certbot --nginx -d ${APP_DOMAIN}
sudo systemctl reload nginx
```

`certbot --nginx` obtains the Let's Encrypt certificate and writes the `ssl_certificate*` paths the
config expects. Run `sudo nginx -t` before reloading to catch syntax errors.

After every reload, look at the end of `/var/log/nginx/error.log`. When a line with `[emerg]` is
there, Nginx refused the new files and goes on with the old ones, although `nginx -t` and the reload
reported no error. This happens when a limit zone keeps its name but gets another key or size. A new
zone name solves it, and so does a restart, which drops the open connections of all sites.

!!! danger "Install the catch-all default server"

    `deploy/nginx/default` closes the connection for the bare IP address and for unknown host names.
    Without it, such requests still reach Django. It replaces the file of the distribution, because
    nginx accepts only one `default_server` per port. On a server with other sites, look at the existing
    file first.

    The `limit_req_zone`/`limit_conn_zone`/`map`/`geo` directives at the top of the site's file belong
    in the `http{}` context, not inside a `server{}` block.

## Domain aliases and typo redirects

Attendees frequently mistype conference domains (for example `talk.pycon.de`, `video.pycon.de`, or
`videos.pycon.de` instead of `talks.pycon.de`). Because the catch-all `default_server` drops unknown
hosts with `444`, each alias needs DNS records and dedicated redirect blocks in Nginx.

`deploy/nginx/talks.example.com` includes commented-out redirect blocks at the bottom of the file:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name talk.example.com video.example.com videos.example.com;

    location / {
        return 301 https://talks.example.com$request_uri;
    }
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    http2 on;
    server_name talk.example.com video.example.com videos.example.com;

    ssl_certificate /etc/letsencrypt/live/talks.example.com-redirects/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/talks.example.com-redirects/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    location / {
        return 301 https://talks.example.com$request_uri;
    }
}
```

Key details of this setup:

- **One-hop HTTP redirects:** Returning `https://talks.example.com$request_uri` on port 80 sends
    HTTP alias requests straight to the canonical HTTPS domain in one redirect instead of two.
- **Path and query preservation:** Always use `$request_uri` (not `$uri`), because `$request_uri`
    keeps the exact path and `?query=string` verbatim.
- **Verify before caching:** Test with `302` or `curl -I https://talk.example.com/talks/?day=2`
    before switching to `301`, because browsers cache `301` responses indefinitely.
- **Keep aliases out of Django settings:** Do **not** add alias domains to `DJANGO_ALLOWED_HOSTS` or
    `DJANGO_CSRF_TRUSTED_ORIGINS` (`docker/.env`). Nginx handles and terminates the redirect before
    traffic reaches uvicorn. Keeping Django's allowlist strictly canonical prevents split session
    cookies and fails closed if Nginx is ever misconfigured.

### TLS certificates for alias domains

Browsers complete the TLS handshake on port 443 before Nginx can return the `301` redirect, so every
alias must be covered by a valid certificate.

1. **Separate certificate (recommended):** Issue one certificate for all redirect aliases, isolated
    from the main site's certificate:

    ```bash
    sudo certbot --nginx --cert-name talks.example.com-redirects \
        -d talk.example.com -d video.example.com -d videos.example.com
    ```

    If an alias DNS record is later removed or broken, renewal of the primary `talks.example.com`
    certificate still succeeds.

2. **Single SAN certificate (simpler):** Add every alias to the primary certificate with
    `sudo certbot --nginx -d talks.example.com -d talk.example.com -d video.example.com -d videos.example.com`.
    This uses one set of certificate files, but any failing alias blocks renewal for the whole
    certificate.

### HSTS caveats

Django's HSTS header (with `includeSubDomains`; `preload` is off in `docker/.env`) applies only to
`talks.example.com` and `*.talks.example.com`; it does not cover sibling domains such as
`talk.example.com`. Because the alias redirect blocks never proxy to Django, they send no HSTS
header by default:

- Do **not** add `preload` to typo alias blocks.
- Once TLS is verified, you may optionally add
    `add_header Strict-Transport-Security "max-age=31536000" always;` inside the port-443 redirect
    block.
- If the apex domain (for example `pycon.de`) ever sets `Strict-Transport-Security` with
    `includeSubDomains`, browsers automatically upgrade all typo subdomains to HTTPS, making a valid
    port-443 certificate on every alias mandatory.
