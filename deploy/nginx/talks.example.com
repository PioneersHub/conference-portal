# ─── http{} context directives ────────────────────────────────────────────────────────────────────
# These must be included in the http{} block (e.g. via /etc/nginx/conf.d/ or a top-level include),
# NOT inside a server{} block.
#
# This file only covers the talks.example.com virtual host.
# Install the file "default" next to this one as well. It is the catch-all for unknown host names;
# without it, direct-IP and wrong-Host scans still reach Django.

# Who a request counts for: the address, or the /64 network for IPv6. One IPv6 connection owns a
# whole /64, so a client could otherwise take a fresh address, and a fresh allowance, every time.
# nginx writes addresses with the zeros shortened ("::"), hence three patterns.
map $remote_addr $limit_key {
    default $binary_remote_addr;
    # The first four groups are written out.
    "~^(?<net_a>(?:[0-9a-f]+:){3}[0-9a-f]+):" $net_a;
    # "::" starts inside the first four groups and hides the rest of the /64.
    "~^(?<net_b>(?:[0-9a-f]+:){1,3}):(?:[0-9a-f]+(?::[0-9a-f]+){0,3})?$" $net_b;
    # Groups two and three are zero, group four is not: 2001::7:a:b:c:d.
    "~^(?<net_c>[0-9a-f]+::[0-9a-f]+):" $net_c;
}

# The venue's public address. All attendees on its Wi-Fi share it, about 2000 people, so it gets
# higher limits than everybody else. Set it before the event and remove it afterwards.
geo $at_venue {
    default 0;
    # 203.0.113.10 1;
}
# nginx does not count a request with an empty key, so each request uses only one pair of zones.
map $at_venue $client_key {
    0 $limit_key;
    1 "";
}
map $at_venue $venue_key {
    0 "";
    1 $limit_key;
}

# A running nginx cannot change the key of a zone: the reload fails, and only the error log says so.
# So give a zone a new name together with a new key.
#
# Requests per second for the pages, with a burst per location. Not too low: outside the venue,
# people also share addresses (an office, a mobile network).
limit_req_zone $client_key zone=pages:10m rate=30r/s;
limit_req_zone $venue_key zone=venue:1m rate=300r/s;
limit_req_status 429;

# Requests in flight.
# Over HTTP/2, limit_conn counts requests, not TCP connections, so one browser loading a page already
# uses several. The cap only stops a single client from hogging every worker.
limit_conn_zone $client_key zone=pages_conn:10m;
limit_conn_zone $venue_key zone=venue_conn:1m;
limit_conn_status 429;

# Static and media files get zones of their own. A page needs many assets, and the speaker page shows
# a photo per speaker, well over a hundred at once. nginx sends them from disk at little cost. In the
# zones above they would use up the allowance for the pages, for everyone behind the same address.
limit_req_zone $limit_key zone=files:10m rate=300r/s;
limit_conn_zone $limit_key zone=files_conn:10m;

# Access log without secrets.
# The iCalendar feed URLs carry a bearer token in the path (calendar clients cannot log in), so the
# log line shows <token> in its place. A query string can hold the code of a Discord sign-in or the
# name of a person someone searched for, so <query> stands for it, in the referrer too. The path is
# enough to find a request, and the app's own logs leave the query out as well.
# Otherwise the format is "combined".
map $request_uri $talks_masked_uri {
    "~^(?<feed_head>/(?:talks/saved/feed|staffing/calendar)/)[^/?]+\.ics(?<feed_mid>[^?]*)\?" "${feed_head}<token>.ics${feed_mid}?<query>";
    "~^(?<feed_path>/(?:talks/saved/feed|staffing/calendar)/)[^/?]+\.ics(?<feed_rest>.*)$" "${feed_path}<token>.ics${feed_rest}";
    "~^(?<plain_path>[^?]*)\?" "${plain_path}?<query>";
    default $request_uri;
}
map $http_referer $talks_masked_referer {
    "" "-";
    "~^(?<referer_head>[^?]*/(?:talks/saved/feed|staffing/calendar)/)[^/?]+\.ics(?<referer_mid>[^?]*)\?" "${referer_head}<token>.ics${referer_mid}?<query>";
    "~^(?<referer_feed>[^?]*/(?:talks/saved/feed|staffing/calendar)/)[^/?]+\.ics(?<referer_rest>.*)$" "${referer_feed}<token>.ics${referer_rest}";
    "~^(?<referer_path>[^?]*)\?" "${referer_path}?<query>";
    default $http_referer;
}
log_format talks_masked '$remote_addr - $remote_user [$time_local] '
                        '"$request_method $talks_masked_uri $server_protocol" $status $body_bytes_sent '
                        '"$talks_masked_referer" "$http_user_agent"';

# Drop requests with an empty User-Agent.
# All real browsers and the Let's Encrypt ACME client send one.
map $http_user_agent $bad_ua {
    default 0;
    "" 1;
}

# Django (uvicorn) upstream.
upstream django_talks_app {
    server 127.0.0.1:8000;
    # Reuse connections to uvicorn instead of opening one per request. uvicorn closes an idle
    # connection after 5 seconds, so nginx must drop it first, or it may send a request on a socket
    # uvicorn is closing and answer 502.
    keepalive 16;
    keepalive_timeout 4s;
}

# ─── HTTP -> HTTPS redirect ───────────────────────────────────────────────────────────────────────
server {
    listen 80;
    listen [::]:80;
    server_name talks.example.com;
    access_log /var/log/nginx/access.log talks_masked;
    server_tokens off;

    location / {
        # Not $host: that is whatever name the client sent.
        return 301 https://$server_name$request_uri;
    }
}

# ─── HTTPS virtual host ───────────────────────────────────────────────────────────────────────────
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    http2 on;
    server_name talks.example.com;
    access_log /var/log/nginx/access.log talks_masked;
    server_tokens off;

    # SSL Configuration (Managed by Certbot)
    ssl_certificate /etc/letsencrypt/live/talks.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/talks.example.com/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    # Talk images are uploaded through the Django admin and routinely exceed nginx's 1 MB
    # default, which would otherwise reject them with an opaque 413 before reaching Django.
    client_max_body_size 10m;

    # ── Security headers ──────────────────────────────────────────────────────────────────────────
    # Django sets X-Frame-Options, X-Content-Type-Options, Referrer-Policy, Cross-Origin-Opener-
    # Policy and HSTS on every response it serves (see the SECURITY block in settings.py). Adding
    # them here as well sent each one twice on proxied pages, with contradicting values
    # (SAMEORIGIN next to DENY, a hard-coded preload HSTS next to the configured one). nginx only
    # sets headers on the files it serves itself, in the /static/ and /media/ blocks below.
    # The Content-Security-Policy for pages comes from Django (SECURE_CSP in settings.py), because
    # only Django can give each response the nonce its inline scripts need.

    # ── Compression ───────────────────────────────────────────────────────────────────────────────
    gzip on;
    gzip_vary on;
    gzip_proxied any;
    gzip_comp_level 6;
    gzip_min_length 1000;
    gzip_types application/atom+xml application/javascript application/json application/ld+json application/manifest+json application/rss+xml application/vnd.geo+json application/xml font/eot font/otf font/ttf image/svg+xml text/css text/javascript text/plain text/xml;

    # ── Early-reject junk requests ────────────────────────────────────────────────────────────────
    # These checks run before any proxying, so blocked requests never reach Django
    # (where even a 404 runs auth middleware + DB session lookup).

    # Empty User-Agent: primitive scanners. See the map{} block above.
    if ($bad_ua) {
        return 444;
    }

    # Probe file extensions that this app never serves.
    location ~* \.(php|aspx?|jsp|cgi|env|git|sql|bak|old|orig|save|swp|ini|sh|conf|yml|yaml|toml|log|DS_Store)$ {
        return 444;
    }

    # CMS admin panels, package managers, VCS metadata, and other paths that only appear in
    # automated exploit scanners. Django admin is at /admin/, which none of these patterns match.
    # Each name must end at a "/", a "." or the end of the path, so an app path that only starts
    # with one of these words (an event slug "sqlday", say) still reaches Django.
    location ~* ^/(wp-admin|wp-login|wp-content|wp-includes|wordpress|xmlrpc)(/|\.|$) {
        return 444;
    }
    location ~* ^/(phpmyadmin|pma|adminer|dbadmin|myadmin|mysql|sql)(/|\.|$) {
        return 444;
    }
    location ~* ^/(\.git|\.env|\.svn|\.hg|\.DS_Store)(/|\.|$) {
        return 444;
    }
    location ~* ^/(vendor|node_modules)/ {
        return 444;
    }
    location ~* ^/(composer|package|Gruntfile|Makefile|Rakefile)(\.(json|lock|js))?$ {
        return 444;
    }
    location ~* ^/(cgi-bin|shell|console)(/|\.|$) {
        return 444;
    }
    location ~* ^/(scripts/|setup\.php|install\.php|config\.php) {
        return 444;
    }
    location ~* ^/(telescope|_ignition|_profiler|__debug__|elmah\.axd)(/|$) {
        return 444;
    }
    location ~* ^/debug/default/view {
        return 444;
    }

    # ── Static files ──────────────────────────────────────────────────────────────────────────────
    # "^~" makes this a prefix match that wins over the regex locations above, so asset URLs are
    # never tested against the exploit-path patterns.
    location ^~ /static/ {
        limit_conn files_conn 500;
        limit_req zone=files burst=600 nodelay;
        alias /var/cache/talks.example.com/staticfiles/;
        expires 30d;
        add_header Cache-Control "public, max-age=2592000, immutable";
        # Django never sees these requests, so the headers that matter for assets are set here.
        # "always" adds them to error responses (a 404 for a missing file) too.
        add_header X-Content-Type-Options nosniff always;
        add_header Referrer-Policy strict-origin-when-cross-origin always;
    }

    # ── Media files ───────────────────────────────────────────────────────────────────────────────
    location ^~ /media/ {
        limit_conn files_conn 500;
        limit_req zone=files burst=600 nodelay;
        alias /var/opt/talks.example.com/media/;
        # The app container writes to this folder. A symbolic link in it could point at any file that
        # nginx may read, so nginx does not follow one.
        disable_symlinks on from=/var/opt/talks.example.com/media;
        expires 30d;
        # Uploaded files: never sniffed into another type, and never run as a page. The sandbox CSP
        # keeps a file that opens as a document (an SVG, say) from running script on this origin.
        add_header X-Content-Type-Options nosniff always;
        add_header Referrer-Policy strict-origin-when-cross-origin always;
        add_header Content-Security-Policy "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox" always;
    }

    # ── Django app ───────────────────────────────────────────────────────────────────────────────
    location / {
        # Only one of the two pairs counts a request: see $client_key and $venue_key at the top.
        limit_conn pages_conn 100;
        limit_req zone=pages burst=10;
        limit_conn venue_conn 500;
        limit_req zone=venue burst=300;
        proxy_pass http://django_talks_app;
        # HTTP/1.1 with an empty Connection header keeps the upstream connection open for reuse
        # (see keepalive in the upstream block). The app has no WebSocket endpoints, so there is no
        # Upgrade header to pass on.
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_redirect off;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $server_name;

        # Buffer settings for better performance
        proxy_buffer_size 128k;
        proxy_buffers 4 256k;
        proxy_busy_buffers_size 256k;

        # Timeouts
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
        proxy_read_timeout 60s;
    }
}

# ─── Optional: domain alias and typo redirects ────────────────────────────────────────────────────
# Uncomment these blocks to redirect mistyped domains (for example talk., video., or videos.) to
# the canonical HTTPS domain while preserving the path and query string ($request_uri).
#
# Notes before enabling:
# - Point DNS (A/AAAA or CNAME) for each alias at this server. Because the catch-all default_server
#   drops unknown hosts with 444, aliases only work once listed here.
# - Do NOT add alias domains to the main server_name above or to Django's DJANGO_ALLOWED_HOSTS /
#   DJANGO_CSRF_TRUSTED_ORIGINS: Nginx terminates and redirects them before uvicorn.
# - Issue a separate certificate for the redirect aliases so a removed or broken alias DNS record
#   cannot block renewal of the main talks.example.com certificate:
#     sudo certbot --nginx --cert-name talks.example.com-redirects \
#       -d talk.example.com -d video.example.com -d videos.example.com
# - Test with 302 (or curl -I) before switching to 301, because browsers cache 301 indefinitely.
# - Do NOT enable HSTS preload on alias domains. Once TLS is verified, you may optionally add
#   `add_header Strict-Transport-Security "max-age=31536000" always;` inside the port-443 block.
#
# server {
#     listen 80;
#     listen [::]:80;
#     server_name talk.example.com video.example.com videos.example.com;
#
#     location / {
#         return 301 https://talks.example.com$request_uri;
#     }
# }
#
# server {
#     listen 443 ssl;
#     listen [::]:443 ssl;
#     http2 on;
#     server_name talk.example.com video.example.com videos.example.com;
#
#     ssl_certificate /etc/letsencrypt/live/talks.example.com-redirects/fullchain.pem;
#     ssl_certificate_key /etc/letsencrypt/live/talks.example.com-redirects/privkey.pem;
#     include /etc/letsencrypt/options-ssl-nginx.conf;
#     ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;
#
#     location / {
#         return 301 https://talks.example.com$request_uri;
#     }
# }
