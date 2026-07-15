from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

_API_PATH = "/wp-json/tribe/events/v1"


class WordPressClient:
    """Client for The Events Calendar REST API on a WordPress site."""

    def __init__(
        self,
        base_url: str,
        username: str,
        app_password: str,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._base_url = str(base_url).rstrip("/")
        self._client = httpx.Client(
            auth=(username, app_password),
            timeout=timeout,
            headers={"Accept": "application/json", "User-Agent": "migrate-calendar/0.1"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "WordPressClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def list_all_event_ids(self) -> list[int]:
        """Union of event IDs from wp/v2/tribe_events (current posts) and
        tribe/tickets/v1/tickets (past events still referenced by any ticket).

        TEC's public events endpoint hides past events entirely. The wp/v2 listing
        shows only currently-published posts. But every ticketed event leaves a
        ticket record that references the event's post_id, which we can then
        fetch individually via get_event(). This union reliably surfaces the
        complete historical catalog.
        """
        ids: set[int] = set()

        # wp/v2/tribe_events — live event posts
        page = 1
        while True:
            response = self._client.get(
                f"{self._base_url}/wp-json/wp/v2/tribe_events",
                params={"per_page": 100, "page": page},
            )
            response.raise_for_status()
            items = response.json()
            for item in items:
                if "id" in item:
                    ids.add(int(item["id"]))
            total_pages = int(response.headers.get("X-WP-TotalPages", "1"))
            if page >= total_pages or not items:
                break
            page += 1

        # tribe/tickets/v1/tickets — event IDs for any ticketed (incl. past) event
        page = 1
        while True:
            response = self._client.get(
                f"{self._base_url}/wp-json/tribe/tickets/v1/tickets",
                params={"per_page": 100, "page": page},
            )
            response.raise_for_status()
            body = response.json()
            for ticket in body.get("tickets", []):
                pid = ticket.get("post_id")
                if pid is not None:
                    ids.add(int(pid))
            total_pages = int(body.get("total_pages") or 1)
            if page >= total_pages:
                break
            page += 1

        return sorted(ids)

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        """Fetch an event by ID using the TEC-enriched v1 endpoint.

        Works for past, trashed, and private events as long as the caller is
        authenticated. Returns None on 404.
        """
        response = self._client.get(
            f"{self._base_url}{_API_PATH}/events/{event_id}"
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def list_venues(self) -> list[dict[str, Any]]:
        return list(self._iter_paginated("venues", key="venues"))

    def list_organizers(self) -> list[dict[str, Any]]:
        return list(self._iter_paginated("organizers", key="organizers"))

    def _iter_paginated(self, endpoint: str, *, key: str) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            response = self._client.get(
                f"{self._base_url}{_API_PATH}/{endpoint}",
                params={"per_page": 100, "page": page},
            )
            response.raise_for_status()
            body = response.json()
            items = body.get(key) or []
            for item in items:
                yield item
            if not body.get("next_rest_url"):
                break
            page += 1

    def download_image(self, url: str, dest: Path) -> str:
        """Download an image to `dest`, return its Content-Type."""
        response = self._client.get(url)
        response.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(response.content)
        return response.headers.get("content-type", "application/octet-stream")
