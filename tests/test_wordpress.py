import base64

import httpx
import pytest
import respx

from migrate_calendar.wordpress import WordPressClient


BASE_URL = "https://training.example.com"


@pytest.fixture
def client() -> WordPressClient:
    return WordPressClient(
        base_url=BASE_URL,
        username="testuser",
        app_password="aaaa bbbb cccc dddd",
    )


# ---- auth ----


@respx.mock
def test_sends_basic_auth_header(client: WordPressClient) -> None:
    route = respx.get(f"{BASE_URL}/wp-json/tribe/events/v1/events/1").respond(
        json={"id": 1, "title": "x"}
    )

    client.get_event(1)

    assert route.called
    sent_auth = route.calls.last.request.headers["authorization"]
    expected = base64.b64encode(b"testuser:aaaa bbbb cccc dddd").decode("ascii")
    assert sent_auth == f"Basic {expected}"


# ---- pagination ----


@respx.mock
def test_list_all_event_ids_unions_tickets_and_wp_posts(client: WordPressClient) -> None:
    """Site's public events endpoint hides past events. We enumerate event IDs
    via the union of `wp/v2/tribe_events` (live posts) and `tribe/tickets/v1/tickets`
    (event post_ids referenced by any ticket). The union surfaces past/trashed events
    that tickets still reference."""
    respx.get(f"{BASE_URL}/wp-json/wp/v2/tribe_events").respond(
        json=[{"id": 100}, {"id": 101}],
        headers={"X-WP-Total": "2", "X-WP-TotalPages": "1"},
    )
    respx.get(f"{BASE_URL}/wp-json/tribe/tickets/v1/tickets").respond(
        json={
            "tickets": [
                {"post_id": 101},
                {"post_id": 200},
                {"post_id": 201},
            ],
            "total_pages": 1,
        }
    )

    ids = client.list_all_event_ids()

    assert sorted(ids) == [100, 101, 200, 201]


@respx.mock
def test_get_event_by_id_fetches_tec_rich_shape(client: WordPressClient) -> None:
    respx.get(f"{BASE_URL}/wp-json/tribe/events/v1/events/9434").respond(
        json={"id": 9434, "title": "Sample Training", "start_date": "2026-04-21 09:00:00"}
    )

    event = client.get_event(9434)

    assert event["id"] == 9434
    assert event["title"] == "Sample Training"


@respx.mock
def test_get_event_returns_none_for_404(client: WordPressClient) -> None:
    respx.get(f"{BASE_URL}/wp-json/tribe/events/v1/events/9999").respond(404)

    assert client.get_event(9999) is None


# ---- venues / organizers ----


@respx.mock
def test_list_venues_paginates(client: WordPressClient) -> None:
    respx.get(
        f"{BASE_URL}/wp-json/tribe/events/v1/venues",
        params={"per_page": 100, "page": 1},
    ).respond(
        json={
            "venues": [{"id": 11, "venue": "Sydney"}],
            "next_rest_url": "",
        }
    )

    venues = client.list_venues()

    assert venues == [{"id": 11, "venue": "Sydney"}]


@respx.mock
def test_list_organizers(client: WordPressClient) -> None:
    respx.get(
        f"{BASE_URL}/wp-json/tribe/events/v1/organizers",
        params={"per_page": 100, "page": 1},
    ).respond(
        json={
            "organizers": [{"id": 22, "organizer": "Training Team"}],
        }
    )

    organizers = client.list_organizers()

    assert organizers == [{"id": 22, "organizer": "Training Team"}]


# ---- error handling ----


@respx.mock
def test_raises_on_401_with_helpful_message(client: WordPressClient) -> None:
    respx.get(f"{BASE_URL}/wp-json/tribe/events/v1/events/1").respond(401)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        client.get_event(1)

    assert exc_info.value.response.status_code == 401


# ---- image download ----


@respx.mock
def test_download_image_writes_bytes_to_path(client: WordPressClient, tmp_path) -> None:
    respx.get("https://cdn.example.com/img.jpg").respond(
        content=b"\xff\xd8\xff\xe0binary-bytes",
        headers={"content-type": "image/jpeg"},
    )
    dest = tmp_path / "img.jpg"

    content_type = client.download_image("https://cdn.example.com/img.jpg", dest)

    assert dest.read_bytes().startswith(b"\xff\xd8\xff\xe0")
    assert content_type == "image/jpeg"
