from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional

LUMA_SLUG_MAX_LEN = 50

from markdownify import markdownify as _markdownify

_MEETING_URL_PATTERN = re.compile(
    r"https?://(?:[\w-]+\.)*(zoom\.us|meet\.google\.com|teams\.microsoft\.com|teams\.live\.com)/",
    re.IGNORECASE,
)
_SCRIPT_STYLE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)


def html_to_markdown(html: str) -> str:
    if not html:
        return ""
    cleaned = _SCRIPT_STYLE.sub("", html)
    md = _markdownify(cleaned, strip=["script", "style"], heading_style="ATX")
    return md.strip()


def _parse_utc(wp_datetime: str) -> datetime:
    """TEC REST emits 'YYYY-MM-DD HH:MM:SS' for utc_*_date — assume UTC."""
    return datetime.strptime(wp_datetime, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _float_or_none(value: Any) -> Optional[float]:
    if value in (None, "", False):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_geo_address(venue: dict[str, Any]) -> dict[str, str]:
    # Luma's create-event endpoint requires a discriminator `type` on
    # geo_address_json. "manual" = freeform address (no Google/Apple place ID).
    return {
        "type": "manual",
        "address": str(venue.get("address") or ""),
        "city": str(venue.get("city") or ""),
        "region": str(venue.get("province") or venue.get("stateprovince") or ""),
        "country": str(venue.get("country") or ""),
        "postal_code": str(venue.get("zip") or ""),
    }


def _build_provenance_footer(event: dict[str, Any], *, source_label: str = "example.com") -> str:
    lines = ["", "---", "", f"*Imported from {source_label}.*"]
    original_url = event.get("url")
    if original_url:
        lines.append(f"- Original: <{original_url}>")
    organizers = event.get("organizer") or []
    if isinstance(organizers, list):
        names = [o.get("organizer") for o in organizers if isinstance(o, dict) and o.get("organizer")]
        if names:
            lines.append(f"- Organizer: {', '.join(names)}")
    custom = event.get("custom_fields") or {}
    if isinstance(custom, dict):
        for field in custom.values():
            if isinstance(field, dict):
                label = field.get("label")
                value = field.get("value")
                if label and value:
                    lines.append(f"- {label}: {value}")
    return "\n".join(lines)


def _resolve_meeting_url(event: dict[str, Any]) -> Optional[str]:
    """Find the best meeting URL across TEC's multiple sources:
    `meetings.google.url` / `meetings.zoom.url` > `virtual_url` > `website` (if meeting-shaped)."""
    meetings = event.get("meetings")
    if isinstance(meetings, dict):
        for provider in ("google", "zoom", "microsoft", "webex"):
            slot = meetings.get(provider)
            if isinstance(slot, dict) and slot.get("url"):
                return slot["url"]

    virtual = (event.get("virtual_url") or "").strip()
    if virtual:
        return virtual

    website = (event.get("website") or "").strip()
    if website and _MEETING_URL_PATTERN.match(website):
        return website

    return None


def _normalize_slug(
    slug: str,
    *,
    wp_id: Optional[int] = None,
    max_len: int = LUMA_SLUG_MAX_LEN,
) -> str:
    """Produce a Luma-ready slug that fits the length cap and is globally unique.

    When `wp_id` is supplied (the normal case), we always append it as a suffix —
    Luma appears to reserve slugs even after deletion, so re-using a bare WordPress
    slug can collide with a previous migration attempt. The WP post ID makes every
    slug unique per event without any network round-trip. Falls back to a hash
    suffix when no `wp_id` is available.
    """
    if not slug:
        return str(wp_id) if wp_id is not None else ""
    suffix = str(wp_id) if wp_id is not None else hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
    head_len = max_len - len(suffix) - 1  # -1 for the joining hyphen
    head = slug[:head_len].rstrip("-") if head_len > 0 else ""
    return f"{head}-{suffix}" if head else suffix


def _instructor_email_from_name(name: str, *, email_domain: str = "example.com") -> Optional[str]:
    """Derive an instructor email from their display name.

    Format: first.middle.last@<email_domain>, lowercase, ASCII-folded.
    Hyphens inside a token are preserved ("Anne-Marie" -> "anne-marie").
    Apostrophes and other non-alphanumerics (except hyphens) are dropped.
    Returns None for blank/single-token/unparsable input.
    """
    if not name:
        return None
    folded = unicodedata.normalize("NFKD", name)
    folded = folded.encode("ascii", "ignore").decode("ascii")
    tokens = [t for t in folded.strip().split() if t]
    if len(tokens) < 2:
        return None
    cleaned: list[str] = []
    for token in tokens:
        kept = "".join(c for c in token if c.isalnum() or c == "-")
        kept = kept.strip("-").lower()
        if kept:
            cleaned.append(kept)
    if len(cleaned) < 2:
        return None
    local = ".".join(cleaned)
    return f"{local}@{email_domain}"


def _extract_instructor_hosts(
    event: dict[str, Any], *, email_domain: str = "example.com"
) -> list[dict[str, str]]:
    custom = event.get("custom_fields") or {}
    if not isinstance(custom, dict):
        return []
    hosts: list[dict[str, str]] = []
    seen: set[str] = set()
    for field in custom.values():
        if not isinstance(field, dict):
            continue
        label = str(field.get("label") or "").strip().lower()
        if label != "instructor":
            continue
        value = str(field.get("value") or "").strip()
        if not value:
            continue
        for name in (n.strip() for n in value.split(",")):
            if not name:
                continue
            email = _instructor_email_from_name(name, email_domain=email_domain)
            if not email or email in seen:
                continue
            seen.add(email)
            hosts.append({"email": email, "name": name, "access_level": "manager"})
    return hosts


def _venue_is_populated(venue: Any) -> bool:
    # TEC returns `[]` when unset — discovered during live probing.
    if not venue:
        return False
    if isinstance(venue, list):
        return False
    return isinstance(venue, dict)


def wp_event_to_luma_payload(
    event: dict[str, Any],
    *,
    now: datetime,
    tint_color: Optional[str] = None,
    source_domain: str = "example.com",
) -> dict[str, Any]:
    """
    Pure transform from a TEC REST event object into a Luma create-event payload.

    Does NOT upload the cover image — the source URL is passed through in the
    private `_source_image_url` key, which the loader consumes and strips before
    sending to Luma.

    `source_domain` is used both for the provenance footer ("Imported from
    <source_domain>") and to derive instructor emails (name@<source_domain>) —
    callers should pass the actual WordPress site's domain.
    """
    start_utc = _parse_utc(event["utc_start_date"])
    end_utc = _parse_utc(event["utc_end_date"])

    description_md = html_to_markdown(event.get("description") or "")
    description_md = (
        description_md + "\n" + _build_provenance_footer(event, source_label=source_domain)
    ).strip()

    payload: dict[str, Any] = {
        "name": html.unescape(event["title"]),
        "slug": _normalize_slug(event.get("slug") or "", wp_id=event.get("id")),
        "start_at": _iso_z(start_utc),
        "end_at": _iso_z(end_utc),
        "timezone": event.get("timezone") or "UTC",
        "description_md": description_md,
        "visibility": "private" if end_utc < now else "public",
        "reminders_disabled": True,
        "show_guest_list": False,
        "registration_questions": [
            {
                "id": "company-question",
                "question_type": "company",
                "required": True,
                "collect_job_title": True,
                "label": "Which franchise do you work for?",
            }
        ],
    }

    if tint_color:
        payload["tint_color"] = tint_color

    # Hosts are applied via a separate endpoint (/v1/event/hosts/create) after the
    # event is created, so stash them in a private key that create_event will strip.
    hosts = _extract_instructor_hosts(event, email_domain=source_domain)
    if hosts:
        payload["_hosts"] = hosts

    if event.get("status") == "trash":
        payload["_skip_reason"] = "wp_status_trash"

    venue = event.get("venue")
    if _venue_is_populated(venue):
        payload["geo_address_json"] = _build_geo_address(venue)
        lat = _float_or_none(venue.get("geo_lat"))
        lng = _float_or_none(venue.get("geo_lng"))
        if lat is not None and lng is not None:
            payload["coordinate"] = {"latitude": lat, "longitude": lng}

    meeting_url = _resolve_meeting_url(event)
    if meeting_url:
        payload["meeting_url"] = meeting_url

    image = event.get("image")
    if image and isinstance(image, dict) and image.get("url"):
        payload["_source_image_url"] = image["url"]

    return payload
