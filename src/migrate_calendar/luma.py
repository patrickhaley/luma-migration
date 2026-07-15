from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import httpx

_BASE_URL = "https://public-api.luma.com/v1"


class LumaEmailSafetyError(RuntimeError):
    """Raised when a caller asks to send emails without passing the safety confirmation."""


class LumaAPIError(httpx.HTTPStatusError):
    """HTTP error from Luma that preserves the response body in its message.

    Subclasses httpx.HTTPStatusError so existing `except httpx.HTTPStatusError`
    callers still catch it.
    """

    def __init__(self, exc: httpx.HTTPStatusError) -> None:
        response = exc.response
        body = response.text or ""
        if len(body) > 2048:
            body = body[:2048] + "…[truncated]"
        message = (
            f"{exc.request.method} {exc.request.url} → "
            f"{response.status_code} {response.reason_phrase}: {body}"
        )
        super().__init__(message, request=exc.request, response=response)
        self.body_text = body


def _raise_for_status(response: httpx.Response) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise LumaAPIError(exc) from exc


class LumaClient:
    """Client for the Luma Calendar public API.

    Email safety is enforced at this layer. By default, `add_guests` sends the
    suppress-email flag to Luma. Enabling notifications requires the caller to
    pass BOTH `send_emails=True` and `confirm_safety=True` — a single-parameter
    mistake cannot trigger an email blast.
    """

    def __init__(
        self,
        api_key: str,
        calendar_api_id: str,
        *,
        timeout: float = 60.0,
    ) -> None:
        self._api_key = api_key
        self._calendar_api_id = calendar_api_id
        self._client = httpx.Client(
            base_url=_BASE_URL,
            timeout=timeout,
            headers={
                "x-luma-api-key": api_key,
                "Accept": "application/json",
                "User-Agent": "migrate-calendar/0.1",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "LumaClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- events ----

    def create_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        clean = {k: v for k, v in payload.items() if not k.startswith("_")}
        clean["calendar_api_id"] = self._calendar_api_id
        response = self._client.post("/event/create", json=clean)
        _raise_for_status(response)
        return response.json()

    def get_event(self, event_api_id: str) -> dict[str, Any]:
        response = self._client.get("/event/get", params={"api_id": event_api_id})
        _raise_for_status(response)
        return response.json()

    # ---- tags ----

    def add_event_host(
        self,
        *,
        event_id: str,
        email: str,
        name: Optional[str] = None,
        access_level: str = "manager",
        is_visible: bool = True,
    ) -> dict[str, Any]:
        """Add a host to an existing event.

        `access_level` is one of 'none', 'check-in', 'manager' (default).
        If the host already has a Luma profile, `name` is ignored by Luma.
        """
        body: dict[str, Any] = {
            "event_id": event_id,
            "email": email,
            "access_level": access_level,
            "is_visible": is_visible,
        }
        if name:
            body["name"] = name
        response = self._client.post("/event/hosts/create", json=body)
        _raise_for_status(response)
        return response.json() if response.content else {}

    def apply_event_tag(self, *, tag: str, event_api_ids: list[str]) -> dict[str, Any]:
        """Apply a calendar-scoped tag to one or more events.

        `tag` is a tag name or tag ID — the endpoint accepts either.
        """
        # Luma docs: `event_api_ids` is deprecated in favor of `event_ids`; both
        # accept the same `evt-…` values the rest of the API uses.
        response = self._client.post(
            "/calendar/event-tags/apply",
            json={"tag": tag, "event_ids": event_api_ids},
        )
        _raise_for_status(response)
        return response.json() if response.content else {}

    # ---- images ----

    def upload_image(self, path: Path, *, content_type: str) -> str:
        """Upload an image via Luma's two-step signed-URL flow. Returns CDN URL."""
        step1 = self._client.post(
            "/images/create-upload-url",
            json={"content_type": content_type},
        )
        _raise_for_status(step1)
        body = step1.json()
        upload_url = body["upload_url"]
        # Luma renamed `cdn_url` → `file_url` in the response. Accept either so
        # we tolerate them flipping back and old fixtures.
        cdn_url = body.get("file_url") or body["cdn_url"]

        with Path(path).open("rb") as fh:
            step2 = httpx.put(
                upload_url,
                content=fh.read(),
                headers={"content-type": content_type},
                timeout=self._client.timeout,
            )
        step2.raise_for_status()
        return cdn_url

    # ---- guests ----

    def add_guests(
        self,
        *,
        event_api_id: str,
        guests: list[dict[str, Any]],
        send_emails: bool = False,
        confirm_safety: bool = False,
    ) -> dict[str, Any]:
        if send_emails and not confirm_safety:
            raise LumaEmailSafetyError(
                "add_guests(send_emails=True) requires confirm_safety=True. "
                "This is a deliberate guard against accidental email blasts."
            )

        payload: dict[str, Any] = {
            "event_api_id": event_api_id,
            "guests": guests,
            "send_emails": send_emails,
        }
        response = self._client.post("/event/add-guests", json=payload)
        _raise_for_status(response)
        return response.json()
