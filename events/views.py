"""Public views for event-level metadata such as the dynamic web app manifest."""

from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.contrib.staticfiles.storage import staticfiles_storage
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_safe

from event_talks.context_processors import branding, static_file_exists


if TYPE_CHECKING:
    from django.http import HttpRequest


_PNG = "image/png"


def _manifest_icons(ctx: dict[str, Any]) -> list[dict[str, str]]:
    """Build manifest icon entries from uploaded media icons or verified static icons."""
    media_icons: dict[str, str] = ctx.get("brand_media_icons") or {}
    if "icon_192" in media_icons and "icon_512" in media_icons:
        return [
            {"src": media_icons["icon_192"], "sizes": "192x192", "type": _PNG},
            {"src": media_icons["icon_512"], "sizes": "512x512", "type": _PNG},
        ]

    subdir: str = ctx.get("brand_assets_subdir") or ""
    if not subdir:
        return []

    icons: list[dict[str, str]] = []
    for size in (192, 512):
        path = f"images/{subdir}/android-chrome-{size}x{size}.png"
        if static_file_exists(path):
            icons.append(
                {
                    "src": staticfiles_storage.url(path),
                    "sizes": f"{size}x{size}",
                    "type": _PNG,
                },
            )
    return icons


@login_not_required
@require_safe
def site_webmanifest(request: HttpRequest) -> HttpResponse:
    """Serve a per-event Web App Manifest with valid icon URLs and theme color."""
    ctx = branding(request)
    event_name: str = ctx["brand_event_name"]
    title: str = ctx["brand_title"]
    payload: dict[str, Any] = {
        "name": title,
        "short_name": event_name or title,
        "start_url": "/",
        "display": "standalone",
        "theme_color": ctx["brand_theme_color"],
        "background_color": "#ffffff",
        "icons": _manifest_icons(ctx),
    }
    return JsonResponse(payload, content_type="application/manifest+json")


@lru_cache(maxsize=1)
def _load_service_worker_source() -> str:
    """Read ``templates/sw.js`` once per process so ``/sw.js`` avoids context processors and I/O."""
    return (Path(settings.BASE_DIR) / "templates" / "sw.js").read_text(encoding="utf-8")


@login_not_required
@require_safe
def service_worker(_request: HttpRequest) -> HttpResponse:
    """Serve the root-scoped Service Worker with no-cache headers so updates roll out promptly."""
    response = HttpResponse(
        _load_service_worker_source(),
        content_type="application/javascript; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    return response
