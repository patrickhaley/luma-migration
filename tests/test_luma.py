import httpx
import pytest
import respx

from migrate_calendar.luma import LumaAPIError, LumaClient, LumaEmailSafetyError


LUMA_BASE = "https://public-api.luma.com/v1"


@pytest.fixture
def client() -> LumaClient:
    return LumaClient(api_key="secret_test", calendar_api_id="cal-abc")


# ---- auth header ----


@respx.mock
def test_sends_x_luma_api_key_header(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/create").respond(
        json={"api_id": "evt-1", "url": "https://lu.ma/x"}
    )

    client.create_event({"name": "x", "start_at": "2025-01-01T00:00:00Z", "timezone": "UTC"})

    sent = route.calls.last.request.headers.get("x-luma-api-key")
    assert sent == "secret_test"


# ---- create_event ----


@respx.mock
def test_create_event_attaches_calendar_api_id(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/create").respond(
        json={"api_id": "evt-1", "url": "https://lu.ma/x"}
    )

    client.create_event({"name": "x", "start_at": "2025-01-01T00:00:00Z", "timezone": "UTC"})

    body = route.calls.last.request.content
    assert b'"calendar_api_id":"cal-abc"' in body


@respx.mock
def test_create_event_returns_api_id_and_url(client: LumaClient) -> None:
    respx.post(f"{LUMA_BASE}/event/create").respond(
        json={"api_id": "evt-42", "url": "https://lu.ma/training-42"}
    )

    result = client.create_event({"name": "x", "start_at": "2025-01-01T00:00:00Z", "timezone": "UTC"})

    assert result["api_id"] == "evt-42"
    assert result["url"] == "https://lu.ma/training-42"


@respx.mock
def test_create_event_strips_private_source_image_url_key(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/create").respond(
        json={"api_id": "evt-1", "url": "https://lu.ma/x"}
    )

    client.create_event({
        "name": "x",
        "start_at": "2025-01-01T00:00:00Z",
        "timezone": "UTC",
        "_source_image_url": "https://cdn.example.com/img.jpg",
    })

    body = route.calls.last.request.content
    assert b"_source_image_url" not in body


# ---- upload_image (two-step signed URL flow) ----


@respx.mock
def test_upload_image_two_step_flow(client: LumaClient, tmp_path) -> None:
    img = tmp_path / "cover.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    respx.post(f"{LUMA_BASE}/images/create-upload-url").respond(
        json={
            "upload_url": "https://storage.example.com/signed-put?sig=abc",
            "cdn_url": "https://cdn.lu.ma/abc/cover.jpg",
        }
    )
    put_route = respx.put("https://storage.example.com/signed-put").respond(200)

    cdn_url = client.upload_image(img, content_type="image/jpeg")

    assert cdn_url == "https://cdn.lu.ma/abc/cover.jpg"
    assert put_route.called
    assert put_route.calls.last.request.headers["content-type"] == "image/jpeg"
    assert put_route.calls.last.request.content.startswith(b"\xff\xd8\xff\xe0")


# ---- add_guests: EMAIL SAFETY ----


@respx.mock
def test_add_guests_default_suppresses_emails(client: LumaClient) -> None:
    """CRITICAL: by default, add_guests must NOT send emails.

    This is enforced at the client level, not left to callers.
    """
    route = respx.post(f"{LUMA_BASE}/event/add-guests").respond(json={"ok": True})

    client.add_guests(
        event_api_id="evt-1",
        guests=[{"email": "alice@example.com", "name": "Alice"}],
    )

    body = route.calls.last.request.content
    # The client must include the known email-suppression parameter.
    # We accept any of the candidate field names Luma may have:
    assert (
        b'"send_emails":false' in body
        or b'"send_email":false' in body
        or b'"skip_invite_email":true' in body
    )


def test_add_guests_explicit_send_requires_both_flags(client: LumaClient) -> None:
    """Second layer: enabling emails requires BOTH send_emails=True and confirm_safety=True.

    This mirrors the CLI's `--allow-guest-emails` flag — a single-line code error
    shouldn't be able to trigger emails.
    """
    with pytest.raises(LumaEmailSafetyError):
        client.add_guests(
            event_api_id="evt-1",
            guests=[{"email": "alice@example.com", "name": "Alice"}],
            send_emails=True,  # missing confirm_safety
        )


@respx.mock
def test_add_guests_emails_enabled_when_both_safety_flags_set(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/add-guests").respond(json={"ok": True})

    client.add_guests(
        event_api_id="evt-1",
        guests=[{"email": "alice@example.com", "name": "Alice"}],
        send_emails=True,
        confirm_safety=True,
    )

    body = route.calls.last.request.content
    # When enabled, the suppression flag should be absent or false's inverse.
    assert (
        b'"send_emails":true' in body
        or b'"send_email":true' in body
        or b'"skip_invite_email":false' in body
    )


@respx.mock
def test_add_guests_passes_through_event_api_id_and_guest_list(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/add-guests").respond(json={"ok": True})

    client.add_guests(
        event_api_id="evt-42",
        guests=[
            {"email": "alice@example.com", "name": "Alice"},
            {"email": "bob@example.com", "name": "Bob"},
        ],
    )

    body = route.calls.last.request.content
    assert b'"event_api_id":"evt-42"' in body
    assert b"alice@example.com" in body
    assert b"bob@example.com" in body


# ---- error handling ----


@respx.mock
def test_create_event_raises_on_http_error(client: LumaClient) -> None:
    respx.post(f"{LUMA_BASE}/event/create").respond(500, json={"error": "boom"})

    with pytest.raises(httpx.HTTPStatusError):
        client.create_event({"name": "x", "start_at": "2025-01-01T00:00:00Z", "timezone": "UTC"})


@respx.mock
def test_add_event_host_posts_required_fields(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/hosts/create").respond(json={"ok": True})

    client.add_event_host(
        event_id="evt-abc",
        email="jordan.lee@example.com",
        name="Jordan Lee",
    )

    body = route.calls.last.request.content
    assert b'"event_id":"evt-abc"' in body
    assert b'"email":"jordan.lee@example.com"' in body
    assert b'"name":"Jordan Lee"' in body
    assert b'"access_level":"manager"' in body


@respx.mock
def test_add_event_host_omits_name_when_not_given(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/event/hosts/create").respond(json={"ok": True})

    client.add_event_host(event_id="evt-abc", email="x@y.com")

    body = route.calls.last.request.content
    assert b'"name"' not in body


@respx.mock
def test_apply_event_tag_posts_to_correct_endpoint(client: LumaClient) -> None:
    route = respx.post(f"{LUMA_BASE}/calendar/event-tags/apply").respond(json={"ok": True})

    client.apply_event_tag(tag="migrated", event_api_ids=["evt-abc", "evt-def"])

    body = route.calls.last.request.content
    assert b'"tag":"migrated"' in body
    assert b'"event_ids":["evt-abc","evt-def"]' in body


@respx.mock
def test_create_event_error_includes_response_body(client: LumaClient) -> None:
    respx.post(f"{LUMA_BASE}/event/create").respond(
        400,
        json={"error": "invalid", "message": "start_at in the past not allowed"},
    )

    with pytest.raises(LumaAPIError) as exc_info:
        client.create_event({"name": "x", "start_at": "2020-01-01T00:00:00Z", "timezone": "UTC"})

    assert "start_at in the past not allowed" in str(exc_info.value)
    assert "400" in str(exc_info.value)
    assert exc_info.value.body_text  # raw body preserved on the exception
