from datetime import datetime, timezone

import pytest

from migrate_calendar.transform import (
    LUMA_SLUG_MAX_LEN,
    _instructor_email_from_name,
    _normalize_slug,
    html_to_markdown,
    wp_event_to_luma_payload,
)


NOW = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)


def _base_event(**overrides):
    """A minimal WP event payload as TEC REST would return. Override for edge cases."""
    base = {
        "id": 1001,
        "url": "https://training.example.com/event/sample/",
        "title": "Sample Training",
        "description": "<p>A training session.</p>",
        "slug": "sample-training",
        "start_date": "2025-07-15 10:00:00",
        "end_date": "2025-07-15 12:00:00",
        "utc_start_date": "2025-07-15 00:00:00",
        "utc_end_date": "2025-07-15 02:00:00",
        "timezone": "Australia/Sydney",
        "all_day": False,
        "image": None,
        "venue": None,
        "organizer": [],
        "website": "",
    }
    base.update(overrides)
    return base


# ---- core field mappings ----


def test_maps_basic_event_fields() -> None:
    event = _base_event()

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["name"] == "Sample Training"
    assert payload["timezone"] == "Australia/Sydney"
    assert payload["slug"] == "sample-training-1001"


def test_start_and_end_are_iso8601_utc() -> None:
    event = _base_event()

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["start_at"] == "2025-07-15T00:00:00Z"
    assert payload["end_at"] == "2025-07-15T02:00:00Z"


def test_description_html_converted_to_markdown() -> None:
    event = _base_event(
        description="<p>Join us for <strong>training</strong>.</p><ul><li>Bring laptop</li></ul>",
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "**training**" in payload["description_md"]
    assert "Bring laptop" in payload["description_md"]


def test_provenance_footer_appended_to_description() -> None:
    event = _base_event(url="https://training.example.com/event/foo/")

    payload = wp_event_to_luma_payload(event, now=NOW)

    md = payload["description_md"]
    assert "training.example.com" in md
    assert "https://training.example.com/event/foo/" in md


def test_organizer_name_included_in_provenance_footer() -> None:
    event = _base_event(
        organizer=[
            {"id": 22, "organizer": "Training Team", "email": "training@x.com"}
        ]
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "Training Team" in payload["description_md"]


# ---- visibility ----


def test_past_event_is_private() -> None:
    event = _base_event(
        start_date="2024-01-01 10:00:00",
        end_date="2024-01-01 12:00:00",
        utc_start_date="2024-01-01 00:00:00",
        utc_end_date="2024-01-01 02:00:00",
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["visibility"] == "private"


def test_future_event_is_public() -> None:
    event = _base_event(
        start_date="2026-01-01 10:00:00",
        end_date="2026-01-01 12:00:00",
        utc_start_date="2026-01-01 00:00:00",
        utc_end_date="2026-01-01 02:00:00",
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["visibility"] == "public"


def test_migrated_events_always_have_reminders_disabled() -> None:
    # Safety: never surprise-notify someone about a migrated event.
    event = _base_event()

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["reminders_disabled"] is True


# ---- venue ----


def test_venue_with_coordinates_produces_geo_fields() -> None:
    event = _base_event(
        venue={
            "id": 11,
            "venue": "Sydney Office",
            "address": "123 Main St",
            "city": "Sydney",
            "province": "NSW",
            "country": "Australia",
            "zip": "2000",
            "geo_lat": "-33.8688",
            "geo_lng": "151.2093",
        }
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["coordinate"] == {
        "latitude": -33.8688,
        "longitude": 151.2093,
    }
    assert payload["geo_address_json"]["type"] == "manual"
    assert payload["geo_address_json"]["address"] == "123 Main St"
    assert payload["geo_address_json"]["city"] == "Sydney"
    assert payload["geo_address_json"]["region"] == "NSW"
    assert payload["geo_address_json"]["country"] == "Australia"
    assert payload["geo_address_json"]["postal_code"] == "2000"


def test_venue_without_coordinates_omits_coordinate_field() -> None:
    event = _base_event(
        venue={
            "id": 11,
            "venue": "Online",
            "address": "",
            "city": "",
            "province": "",
            "country": "",
            "zip": "",
            "geo_lat": "",
            "geo_lng": "",
        }
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "coordinate" not in payload


def test_missing_venue_omits_both_geo_fields() -> None:
    event = _base_event(venue=None)

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "coordinate" not in payload
    assert "geo_address_json" not in payload


def test_empty_list_venue_treated_as_no_venue() -> None:
    # TEC returns venue as [] when absent — discovered during live probing.
    event = _base_event(venue=[])

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "coordinate" not in payload
    assert "geo_address_json" not in payload


# ---- meeting_url ----


def test_zoom_website_becomes_meeting_url() -> None:
    event = _base_event(website="https://us02web.zoom.us/j/1234567890")

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["meeting_url"] == "https://us02web.zoom.us/j/1234567890"


def test_non_meeting_website_is_not_set_as_meeting_url() -> None:
    event = _base_event(website="https://example.com/about")

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "meeting_url" not in payload


def test_empty_website_omits_meeting_url() -> None:
    event = _base_event(website="")

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "meeting_url" not in payload


def test_meetings_google_url_preferred_for_meeting_url() -> None:
    # TEC integrates Google Meet / Zoom through the `meetings` field, which is
    # the authoritative source when present. `website` is rarely set.
    event = _base_event(
        meetings={
            "google": {
                "url": "https://meet.google.com/ojb-jbtj-cic",
                "type": "meeting",
            }
        },
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["meeting_url"] == "https://meet.google.com/ojb-jbtj-cic"


def test_virtual_url_used_when_meetings_absent() -> None:
    event = _base_event(
        is_virtual=True,
        virtual_url="https://us02web.zoom.us/j/abc",
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["meeting_url"] == "https://us02web.zoom.us/j/abc"


def test_html_entities_in_title_are_decoded() -> None:
    # TEC returns titles with HTML entities like &#8211; (en-dash) and &#038; (ampersand).
    event = _base_event(title="ASE &#8211; Confidence &#038; Conversion")

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["name"] == "ASE – Confidence & Conversion"


def test_events_calendar_pro_custom_fields_preserved_in_description() -> None:
    event = _base_event(
        custom_fields={
            "_ecp_custom_2": {"label": "Instructor", "value": "Jordan Lee"},
            "_ecp_custom_8": {"label": "State", "value": "NSW/ACT"},
        }
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    md = payload["description_md"]
    assert "Instructor" in md and "Jordan Lee" in md
    assert "State" in md and "NSW/ACT" in md


def test_skips_event_in_trash_status() -> None:
    # During probing we found 295 events only referenced by tickets, some with
    # status=trash. The caller (CLI) decides what to do; the transform signals
    # via a `_skip_reason` key that the loader must honor.
    event = _base_event(status="trash")

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload.get("_skip_reason") == "wp_status_trash"


# ---- image ----


def test_image_url_carried_into_cover_url_slot_as_none_until_uploaded() -> None:
    # The transform does NOT upload; it just preserves the source URL for the
    # loader to resolve. Until the loader runs, cover_url should be absent so
    # dry-run payloads are valid Luma create-event requests.
    event = _base_event(image={"url": "https://training.example.com/wp-content/img.jpg"})

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "cover_url" not in payload
    # side-channel for the loader:
    assert payload["_source_image_url"] == (
        "https://training.example.com/wp-content/img.jpg"
    )


# ---- html_to_markdown helper ----


@pytest.mark.parametrize(
    "html, expected_substr",
    [
        ("<p>hello</p>", "hello"),
        ("<strong>bold</strong>", "**bold**"),
        ("<em>italic</em>", "*italic*"),
        ('<a href="https://x.com">link</a>', "[link](https://x.com)"),
        ("<ul><li>one</li><li>two</li></ul>", "one"),
    ],
)
def test_html_to_markdown_basic_cases(html: str, expected_substr: str) -> None:
    assert expected_substr in html_to_markdown(html)


def test_html_to_markdown_strips_scripts_and_styles() -> None:
    dangerous = "<script>alert('xss')</script><p>safe</p>"

    result = html_to_markdown(dangerous)

    assert "alert" not in result
    assert "safe" in result


# ---- slug normalization ----


def test_normalize_slug_appends_wp_id() -> None:
    assert _normalize_slug("franchise-owners-monthly", wp_id=9938) == "franchise-owners-monthly-9938"


def test_normalize_slug_caps_long_slugs_at_50_chars() -> None:
    slug = "g-j-construction-supervisor-manager-community-monthly-meetup-online-24"
    normalized = _normalize_slug(slug, wp_id=9938)
    assert len(normalized) <= LUMA_SLUG_MAX_LEN
    assert normalized.endswith("-9938")


def test_normalize_slug_makes_same_prefix_events_unique_via_wp_id() -> None:
    slug = "g-j-construction-supervisor-manager-community-monthly-meetup-online"
    assert _normalize_slug(slug, wp_id=9876) != _normalize_slug(slug, wp_id=9826)


def test_normalize_slug_does_not_end_with_double_hyphen() -> None:
    # If the head-length boundary falls on a hyphen, strip so the suffix joins cleanly.
    slug = "a" * 40 + "-extra-extra-extra"
    assert "--" not in _normalize_slug(slug, wp_id=9999)


def test_normalize_slug_falls_back_to_hash_without_wp_id() -> None:
    slug = "some-very-long-slug-that-exceeds-fifty-characters-by-a-lot"
    normalized = _normalize_slug(slug)
    assert len(normalized) <= LUMA_SLUG_MAX_LEN
    assert _normalize_slug(slug) == _normalize_slug(slug)  # deterministic


def test_payload_uses_normalized_slug() -> None:
    event = _base_event(
        id=1234,
        slug="g-j-construction-supervisor-manager-community-monthly-meetup-online-24",
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert len(payload["slug"]) <= LUMA_SLUG_MAX_LEN
    assert payload["slug"].endswith("-1234")


# ---- registration questions ----


def test_payload_includes_company_registration_question() -> None:
    payload = wp_event_to_luma_payload(_base_event(), now=NOW)

    questions = payload["registration_questions"]
    assert len(questions) == 1
    q = questions[0]
    assert q["question_type"] == "company"
    assert q["required"] is True
    assert q["collect_job_title"] is True
    assert q["label"] == "Which franchise do you work for?"


def test_payload_sets_tint_color_when_provided() -> None:
    payload = wp_event_to_luma_payload(_base_event(), now=NOW, tint_color="#6B7280")

    assert payload["tint_color"] == "#6B7280"


def test_payload_omits_tint_color_when_blank() -> None:
    payload = wp_event_to_luma_payload(_base_event(), now=NOW, tint_color=None)

    assert "tint_color" not in payload


# ---- instructor-as-host ----


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Jordan Lee", "jordan.lee@example.com"),
        ("  Jordan  Lee  ", "jordan.lee@example.com"),
        ("Mary-Anne O'Brien", "mary-anne.obrien@example.com"),
        ("Mary Anne Smith", "mary.anne.smith@example.com"),
        ("José García", "jose.garcia@example.com"),
    ],
)
def test_instructor_email_from_name(name: str, expected: str) -> None:
    assert _instructor_email_from_name(name) == expected


@pytest.mark.parametrize("name", ["", "   ", "Jo", "!!!"])
def test_instructor_email_returns_none_for_unparsable(name: str) -> None:
    assert _instructor_email_from_name(name) is None


def test_instructor_becomes_manager_host() -> None:
    event = _base_event(
        custom_fields={
            "_ecp_custom_2": {"label": "Instructor", "value": "Jordan Lee"},
            "_ecp_custom_8": {"label": "State", "value": "NSW"},
        }
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["_hosts"] == [
        {"email": "jordan.lee@example.com", "name": "Jordan Lee", "access_level": "manager"}
    ]


def test_multiple_instructors_become_multiple_hosts() -> None:
    event = _base_event(
        custom_fields={
            "_ecp_custom_2": {"label": "Instructor", "value": "Jordan Lee, Mary-Anne O'Brien"},
        }
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert payload["_hosts"] == [
        {"email": "jordan.lee@example.com", "name": "Jordan Lee", "access_level": "manager"},
        {"email": "mary-anne.obrien@example.com", "name": "Mary-Anne O'Brien", "access_level": "manager"},
    ]


def test_no_instructor_field_means_no_hosts_key() -> None:
    payload = wp_event_to_luma_payload(_base_event(), now=NOW)

    assert "_hosts" not in payload


def test_single_token_instructor_name_is_skipped() -> None:
    event = _base_event(
        custom_fields={
            "_ecp_custom_2": {"label": "Instructor", "value": "Jo"},
        }
    )

    payload = wp_event_to_luma_payload(event, now=NOW)

    assert "_hosts" not in payload
