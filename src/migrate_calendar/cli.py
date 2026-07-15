"""Typer CLI for the WordPress → Luma calendar migration."""

from __future__ import annotations

import csv
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import urlparse

import typer
from rich.console import Console
from rich.table import Table

from migrate_calendar.config import Settings
from migrate_calendar.db import MappingDB
from migrate_calendar.luma import LumaClient, LumaEmailSafetyError
from migrate_calendar.transform import wp_event_to_luma_payload
from migrate_calendar.wordpress import WordPressClient

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Migrate events from a WordPress site (The Events Calendar) to Luma.",
)
console = Console()
err_console = Console(stderr=True, style="yellow")

EXPORT_DIR = Path("./export")
IMAGES_DIR = EXPORT_DIR / "images"
RSVPS_DIR = EXPORT_DIR / "rsvps"
PAYLOADS_DIR = EXPORT_DIR / "payloads"
SANITIZED_DIR = EXPORT_DIR / "payloads-sanitized"
DRIVE_ARTIFACTS_DIR = EXPORT_DIR / "drive-artifacts"
DRIVE_ARTIFACTS_INDEX = DRIVE_ARTIFACTS_DIR / "index.json"
DRY_RUN_FILE = EXPORT_DIR / "dry-run-payloads.jsonl"
DB_PATH = Path("./migration.db")
LOG_PATH = Path("./migration.log")
TEST_EMAILS_PATH = Path("./test-emails.txt")


def _setup_logging() -> None:
    logging.basicConfig(
        filename=LOG_PATH,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _load_settings() -> Settings:
    try:
        return Settings()
    except Exception as e:
        err_console.print(f"[red]Config error:[/red] {e}")
        raise typer.Exit(2)


def _load_test_emails() -> set[str]:
    if not TEST_EMAILS_PATH.exists():
        return set()
    return {
        line.strip().lower()
        for line in TEST_EMAILS_PATH.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


# ---------- extract ----------


@app.command()
def extract(
    force: Annotated[bool, typer.Option(help="Re-fetch even if cached files exist")] = False,
) -> None:
    """Pull event data from WordPress into ./export/."""
    _setup_logging()
    settings = _load_settings()
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    RSVPS_DIR.mkdir(parents=True, exist_ok=True)

    events_file = EXPORT_DIR / "events.json"
    venues_file = EXPORT_DIR / "venues.json"
    organizers_file = EXPORT_DIR / "organizers.json"

    with WordPressClient(
        base_url=str(settings.wp_base_url),
        username=settings.wp_username,
        app_password=settings.wp_app_password,
    ) as wp:
        if events_file.exists() and not force:
            console.print(f"[dim]Using cached[/dim] {events_file}")
            events = json.loads(events_file.read_text())
        else:
            console.print("Enumerating all event IDs (union of posts + tickets)…")
            ids = wp.list_all_event_ids()
            console.print(f"Found [bold]{len(ids)}[/bold] unique event IDs. Fetching each…")
            events = []
            for i, event_id in enumerate(ids, start=1):
                event = wp.get_event(event_id)
                if event is None:
                    err_console.print(f"  [yellow]skip[/yellow] id={event_id}: 404 (deleted)")
                    continue
                events.append(event)
                if i % 25 == 0 or i == len(ids):
                    console.print(f"  …fetched {i}/{len(ids)}")
            events_file.write_text(json.dumps(events, indent=2))
            console.print(f"Wrote [green]{len(events)}[/green] events to {events_file}")

        # Venues and organizers
        if not venues_file.exists() or force:
            venues = wp.list_venues()
            venues_file.write_text(json.dumps(venues, indent=2))
            console.print(f"Wrote {len(venues)} venues")
        if not organizers_file.exists() or force:
            organizers = wp.list_organizers()
            organizers_file.write_text(json.dumps(organizers, indent=2))
            console.print(f"Wrote {len(organizers)} organizers")

        # Download cover images (only for events we'll actually migrate)
        image_count = 0
        for event in events:
            image = event.get("image")
            if not (isinstance(image, dict) and image.get("url")):
                continue
            url = image["url"]
            ext = Path(url).suffix.split("?", 1)[0] or ".jpg"
            dest = IMAGES_DIR / f"{event['id']}{ext}"
            if dest.exists() and not force:
                continue
            try:
                wp.download_image(url, dest)
                image_count += 1
            except Exception as e:
                err_console.print(f"  [yellow]image skip[/yellow] id={event['id']}: {e}")
        console.print(f"Downloaded {image_count} cover images")

        # RSVPs for ALL non-trash events (past + future). Past events get them
        # for record preservation; future events for invite-resending. Per-event
        # filtering on the server side doesn't work reliably; a single bulk fetch
        # is O(attendees) instead of O(events × attendees).
        all_event_ids = {
            int(e["id"]) for e in events if e.get("status") != "trash"
        }
        if any(not (RSVPS_DIR / f"{eid}.json").exists() for eid in all_event_ids) or force:
            console.print(f"Bulk-fetching attendees for {len(all_event_ids)} events…")
            by_event = _bulk_fetch_attendees_grouped(wp, all_event_ids)
            total = 0
            for eid in all_event_ids:
                rsvps = by_event.get(eid, [])
                dest = RSVPS_DIR / f"{eid}.json"
                dest.write_text(json.dumps(rsvps, indent=2))
                total += len(rsvps)
            console.print(f"Cached RSVPs for {len(all_event_ids)} events ({total} total attendees)")
        else:
            console.print(f"RSVP cache present for all {len(all_event_ids)} events (use --force to refresh)")


def _bulk_fetch_attendees_grouped(
    wp: WordPressClient, event_ids: set[int]
) -> dict[int, list[dict]]:
    """Fetch ALL attendees in one paginated pass, group by event post_id."""
    grouped: dict[int, list[dict]] = {eid: [] for eid in event_ids}
    page = 1
    total_seen = 0
    while True:
        response = wp._client.get(
            f"{wp._base_url}/wp-json/tribe/tickets/v1/attendees",
            params={"per_page": 100, "page": page},
        )
        response.raise_for_status()
        body = response.json()
        attendees = body.get("attendees") or {}
        items = list(attendees.values()) if isinstance(attendees, dict) else attendees
        for a in items:
            post_id = a.get("post_id")
            if post_id is None:
                continue
            post_id = int(post_id)
            if post_id not in grouped:
                continue
            email = (a.get("holder_email") or a.get("email") or "").strip()
            if not email:
                continue
            name = a.get("holder_name") or a.get("title")
            grouped[post_id].append({"email": email, "name": name})
        total_seen += len(items)
        total_pages = int(body.get("total_pages") or 1)
        if page % 5 == 0 or page == total_pages:
            console.print(f"  …attendee page {page}/{total_pages} ({total_seen} scanned)")
        if page >= total_pages or not items:
            break
        page += 1
    return grouped


# ---------- transform ----------


@app.command()
def transform() -> None:
    """Convert cached WP events into Luma payloads."""
    _setup_logging()
    settings = _load_settings()
    events_file = EXPORT_DIR / "events.json"
    if not events_file.exists():
        err_console.print("No ./export/events.json — run `migrate extract` first.")
        raise typer.Exit(1)

    PAYLOADS_DIR.mkdir(parents=True, exist_ok=True)
    events = json.loads(events_file.read_text())
    now = datetime.now(timezone.utc)

    source_domain = urlparse(str(settings.wp_base_url)).netloc

    db = MappingDB(DB_PATH)
    try:
        skipped = 0
        written = 0
        for event in events:
            try:
                payload = wp_event_to_luma_payload(
                    event,
                    now=now,
                    tint_color=settings.luma_tint_color or None,
                    source_domain=source_domain,
                )
            except Exception as e:
                err_console.print(f"  [red]transform error[/red] id={event.get('id')}: {e}")
                continue
            if payload.get("_skip_reason"):
                skipped += 1
                continue
            dest = PAYLOADS_DIR / f"{event['id']}.json"
            dest.write_text(json.dumps(payload, indent=2))
            db.upsert_event_pending(event["id"])
            written += 1
        console.print(f"Wrote [green]{written}[/green] payloads; skipped {skipped} trashed events")
    finally:
        db.close()


# ---------- smoke-test ----------


@app.command(name="smoke-test")
def smoke_test() -> None:
    """Create a throwaway Luma event + one guest addition to verify the API pipeline.

    Emits instructions for the human to verify: (1) event appears private in Luma,
    (2) no notification email was sent to the test recipient.
    """
    _setup_logging()
    settings = _load_settings()

    test_emails = _load_test_emails()
    if not test_emails:
        err_console.print(
            "Create ./test-emails.txt with at least one email (your own) before smoke-testing."
        )
        raise typer.Exit(1)
    test_email = sorted(test_emails)[0]

    with LumaClient(
        api_key=settings.luma_api_key,
        calendar_api_id=settings.luma_calendar_api_id,
    ) as luma:
        console.print("[bold]Creating throwaway event…[/bold]")
        payload = {
            "name": "[MIGRATION SMOKE TEST] delete me",
            "start_at": "2099-01-01T00:00:00Z",
            "end_at": "2099-01-01T01:00:00Z",
            "timezone": "UTC",
            "visibility": "private",
            "reminders_disabled": True,
            "description_md": "Created by migrate-calendar smoke-test. Safe to delete.",
        }
        result = luma.create_event(payload)
        event_api_id = result.get("api_id")
        event_url = result.get("url")
        console.print(f"  created: {event_url}")

        console.print(f"[bold]Adding one guest ({test_email}) with send_emails=False…[/bold]")
        luma.add_guests(
            event_api_id=event_api_id,
            guests=[{"email": test_email, "name": "Smoke Test"}],
        )
        console.print("  add-guests call succeeded")

    console.print()
    console.print("[bold yellow]MANUAL VERIFICATION REQUIRED[/bold yellow]")
    console.print(f"  1. Open {event_url} — confirm visibility=private.")
    console.print(f"  2. Check {test_email} inbox for the next ~2 minutes — it MUST remain silent.")
    console.print("  3. If silent: run `migrate smoke-test --confirm` to record the pass.")
    console.print("  4. Delete the test event in the Luma UI.")


@app.command(name="smoke-test-confirm")
def smoke_test_confirm() -> None:
    """Record that the smoke test passed (no emails sent). Gates RSVP operations."""
    db = MappingDB(DB_PATH)
    try:
        db.record_smoke_test_passed()
        console.print("[green]Smoke test marked passed.[/green] RSVP operations unlocked.")
    finally:
        db.close()


# ---------- load ----------


@app.command()
def load(
    dry_run: Annotated[bool, typer.Option(help="Don't call Luma; write payloads to a single JSONL file")] = False,
    pilot: Annotated[bool, typer.Option(help="Migrate only 1 past + 1 future event, then stop")] = False,
    pilot_ids: Annotated[Optional[str], typer.Option(help="Comma-separated WP IDs to use for pilot instead of auto-pick")] = None,
    limit: Annotated[Optional[int], typer.Option(help="Migrate at most N pending events")] = None,
    retry_failed: Annotated[bool, typer.Option(help="Reset 'failed' events to 'pending' and retry")] = False,
    reset_pilot: Annotated[bool, typer.Option(help="Reset pilot events to pending before running")] = False,
    allow_unsanitized: Annotated[bool, typer.Option(help="Fall back to raw payloads when sanitized versions are missing (CAUTION: publishes unredacted descriptions)")] = False,
) -> None:
    """Push transformed payloads to Luma. Idempotent — already-migrated events are skipped."""
    _setup_logging()
    settings = _load_settings()

    db = MappingDB(DB_PATH)
    try:
        if retry_failed:
            _retry_failed(db)

        pending_ids = _choose_ids_to_migrate(db, pilot, pilot_ids, limit, reset_pilot)
        if not pending_ids:
            console.print("Nothing to migrate. Everything is marked 'migrated'.")
            return

        console.print(f"Migrating [bold]{len(pending_ids)}[/bold] event(s)…")

        if dry_run:
            _dry_run(pending_ids, allow_unsanitized=allow_unsanitized)
            return

        with LumaClient(
            api_key=settings.luma_api_key,
            calendar_api_id=settings.luma_calendar_api_id,
        ) as luma:
            for i, wp_id in enumerate(pending_ids, start=1):
                _load_one(wp_id, luma, db, settings, allow_unsanitized=allow_unsanitized)
                time.sleep(1.0 / max(settings.rate_limit_per_second, 1))
                if i % 10 == 0 or i == len(pending_ids):
                    console.print(f"  …{i}/{len(pending_ids)}")

        if pilot:
            console.print()
            console.print("[bold yellow]PILOT COMPLETE — stopping here.[/bold yellow]")
            for wp_id in pending_ids:
                row = db.get_event(wp_id)
                if row and row.luma_url:
                    console.print(f"  wp:{wp_id} → {row.luma_url}")
            console.print("Review the events on Luma, then approve or adjust transform logic.")
    finally:
        db.close()


def _retry_failed(db: MappingDB) -> None:
    count = 0
    for row in list(db.iter_pending_events()):
        if row.status == "failed":
            db.reset_event_to_pending(row.wp_post_id)
            count += 1
    if count:
        console.print(f"Reset {count} failed event(s) to pending")


def _choose_ids_to_migrate(
    db: MappingDB,
    pilot: bool,
    pilot_ids_str: Optional[str],
    limit: Optional[int],
    reset_pilot: bool,
) -> list[int]:
    if pilot:
        if pilot_ids_str:
            ids = [int(x) for x in pilot_ids_str.split(",") if x.strip()]
        else:
            ids = _auto_pick_pilot_ids()
        if reset_pilot:
            for wp_id in ids:
                db.reset_event_to_pending(wp_id)
        return [i for i in ids if not db.is_migrated(i)]

    pending = [row.wp_post_id for row in db.iter_pending_events() if row.status == "pending"]
    if limit is not None:
        pending = pending[:limit]
    return pending


def _payload_start_at(wp_id: int) -> Optional[datetime]:
    """Read `start_at` from a payload file. Returns None if not present."""
    path = PAYLOADS_DIR / f"{wp_id}.json"
    if not path.exists():
        return None
    payload = json.loads(path.read_text())
    raw = payload.get("start_at")
    if not raw:
        return None
    return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _split_payloads_by_start(now: datetime) -> tuple[set[int], set[int]]:
    """Return (past_ids, future_ids) by reading every payload's start_at."""
    past: set[int] = set()
    future: set[int] = set()
    for path in sorted(PAYLOADS_DIR.glob("*.json")):
        wp_id = int(path.stem)
        payload = json.loads(path.read_text())
        start_at = datetime.strptime(payload["start_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        (past if start_at < now else future).add(wp_id)
    return past, future


def _auto_pick_pilot_ids() -> list[int]:
    """Pick 1 past and 1 future event from the payloads directory, by start date."""
    now = datetime.now(timezone.utc)
    entries = []
    for path in sorted(PAYLOADS_DIR.glob("*.json")):
        payload = json.loads(path.read_text())
        wp_id = int(path.stem)
        start_at = datetime.strptime(payload["start_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        entries.append((start_at, wp_id))

    past = [(dt, wp) for dt, wp in entries if dt < now]
    future = [(dt, wp) for dt, wp in entries if dt >= now]

    picks: list[int] = []
    if past:
        picks.append(sorted(past, key=lambda x: x[0])[-1][1])  # most recent past
    if future:
        picks.append(sorted(future, key=lambda x: x[0])[0][1])  # nearest future
    return picks


def _dry_run(wp_ids: list[int], *, allow_unsanitized: bool = False) -> None:
    DRY_RUN_FILE.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    skipped_unsanitized = 0
    with DRY_RUN_FILE.open("w") as fh:
        for wp_id in wp_ids:
            payload_file = _resolve_payload_file(wp_id, allow_unsanitized=allow_unsanitized)
            if not payload_file:
                if (PAYLOADS_DIR / f"{wp_id}.json").exists():
                    skipped_unsanitized += 1
                continue
            payload = json.loads(payload_file.read_text())
            payload.pop("_sanitize_meta", None)
            fh.write(json.dumps({"wp_id": wp_id, "payload": payload}) + "\n")
            count += 1
    console.print(f"[green]Wrote {count} payloads[/green] to {DRY_RUN_FILE}")
    if skipped_unsanitized:
        err_console.print(
            f"Skipped {skipped_unsanitized} event(s) with no sanitized payload. "
            "Run `migrate sanitize` or pass --allow-unsanitized."
        )


# ---------- sanitize ----------


sanitize_app = typer.Typer(help="Redact and lightly condense descriptions via Claude.")
app.add_typer(sanitize_app, name="sanitize")


def _sanitize_target_ids(pilot: bool, event_ids: Optional[str]) -> Optional[list[int]]:
    if pilot and event_ids:
        err_console.print("Pass either --pilot or --event-ids, not both.")
        raise typer.Exit(2)
    if pilot:
        return _auto_pick_pilot_ids()
    if event_ids:
        return [int(x) for x in event_ids.split(",") if x.strip()]
    return None


def _iter_sanitize_candidates(target_ids: Optional[list[int]], limit: Optional[int]) -> list[int]:
    if target_ids is not None:
        return target_ids
    wp_ids = sorted(int(p.stem) for p in PAYLOADS_DIR.glob("*.json"))
    if limit is not None:
        wp_ids = wp_ids[:limit]
    return wp_ids


def _url_slug(url: str) -> str:
    import hashlib

    return hashlib.sha1(url.encode()).hexdigest()[:10]


def _load_artifact_index() -> list[dict]:
    if not DRIVE_ARTIFACTS_INDEX.exists():
        return []
    return json.loads(DRIVE_ARTIFACTS_INDEX.read_text())


def _artifact_content_path(slug: str) -> Path:
    return DRIVE_ARTIFACTS_DIR / f"{slug}.md"


def _scan_unique_drive_urls() -> list[tuple[str, int, list[int]]]:
    """Return [(url, occurrences, [wp_ids])] sorted by occurrences desc."""
    from migrate_calendar.sanitize import detect_drive_urls

    url_events: dict[str, list[int]] = {}
    for path in sorted(PAYLOADS_DIR.glob("*.json")):
        wp_id = int(path.stem)
        payload = json.loads(path.read_text())
        for url in detect_drive_urls(payload.get("description_md") or ""):
            url_events.setdefault(url, []).append(wp_id)
    return sorted(
        ((url, len(ids), ids) for url, ids in url_events.items()),
        key=lambda x: -x[1],
    )


@sanitize_app.command("artifacts")
def sanitize_artifacts() -> None:
    """Scaffold `export/drive-artifacts/index.json` with one entry per unique Drive URL.

    Re-runnable: existing entries (decision + content file) are preserved. New URLs
    discovered in the payloads are appended with `decision: unset`. Edit the index
    and the corresponding `<slug>.md` files by hand, then re-run `sanitize apply`.
    """
    DRIVE_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)

    existing = {entry["url"]: entry for entry in _load_artifact_index()}
    fresh_urls = _scan_unique_drive_urls()

    new_index: list[dict] = []
    added = 0
    for url, count, wp_ids in fresh_urls:
        if url in existing:
            entry = dict(existing[url])
            entry["occurrences"] = count
            entry["example_wp_ids"] = wp_ids[:5]
        else:
            slug = _url_slug(url)
            entry = {
                "url": url,
                "slug": slug,
                "decision": "unset",
                "occurrences": count,
                "example_wp_ids": wp_ids[:5],
            }
            added += 1
        new_index.append(entry)

    DRIVE_ARTIFACTS_INDEX.write_text(json.dumps(new_index, indent=2) + "\n")
    console.print(
        f"[green]{len(new_index)} unique Drive URL(s)[/green] in index ({added} new). "
        f"Edit {DRIVE_ARTIFACTS_INDEX} — set each `decision` to `paste` | `drop` | `keep-link`. "
        f"For `paste`, create `./{DRIVE_ARTIFACTS_DIR.name}/<slug>.md` with the file's contents."
    )
    _print_artifact_status(new_index)


@sanitize_app.command("status")
def sanitize_status() -> None:
    """Show resolved vs unresolved Drive URLs from the artifact index."""
    index = _load_artifact_index()
    if not index:
        console.print(f"No index yet. Run `migrate sanitize artifacts` first.")
        return
    _print_artifact_status(index)


def _print_artifact_status(index: list[dict]) -> None:
    table = Table(title="Drive artifact status")
    table.add_column("Decision")
    table.add_column("URLs", justify="right")
    table.add_column("Events", justify="right")
    buckets: dict[str, tuple[int, int]] = {}
    for entry in index:
        decision = entry.get("decision") or "unset"
        urls_n, events_n = buckets.get(decision, (0, 0))
        buckets[decision] = (urls_n + 1, events_n + int(entry.get("occurrences") or 0))
    for decision in ("unset", "paste", "drop", "keep-link"):
        if decision in buckets:
            u, e = buckets[decision]
            table.add_row(decision, str(u), str(e))
    console.print(table)
    missing_content: list[str] = []
    for entry in index:
        if entry.get("decision") == "paste":
            path = _artifact_content_path(entry["slug"])
            if not path.exists() or not path.read_text().strip():
                missing_content.append(f"{entry['slug']}.md ({entry['url'][:70]})")
    if missing_content:
        err_console.print(
            f"[yellow]{len(missing_content)} paste entry(ies) missing content:[/yellow]"
        )
        for m in missing_content:
            err_console.print(f"  {m}")


def _resolve_event_directives(drive_urls: list[str]) -> list[dict]:
    """Return per-URL directives for an event's Drive URLs, resolved through the index.

    Raises if any URL is unresolved (decision=unset) or missing from the index,
    or if a `paste` entry has no content file. `keep-link` entries may optionally
    carry content (a short blurb); missing content for `keep-link` is allowed.
    """
    index = {entry["url"]: entry for entry in _load_artifact_index()}
    directives: list[dict] = []
    for url in drive_urls:
        entry = index.get(url)
        if not entry:
            raise KeyError(f"Drive URL not in artifact index: {url}")
        decision = entry.get("decision") or "unset"
        if decision == "unset":
            raise ValueError(f"Drive URL has no decision yet: {url}")
        directive: dict = {"url": url, "decision": decision}
        content_path = _artifact_content_path(entry["slug"])
        content = content_path.read_text().strip() if content_path.exists() else ""
        if decision == "paste":
            if not content:
                raise FileNotFoundError(
                    f"`paste` entry for {url} is missing content at {content_path}"
                )
            directive["content"] = content
        elif decision == "keep-link" and content:
            directive["content"] = content
        directives.append(directive)
    return directives


@sanitize_app.command("apply")
def sanitize_apply(
    pilot: Annotated[bool, typer.Option(help="Sanitize only the auto-picked pilot events")] = False,
    event_ids: Annotated[Optional[str], typer.Option("--event-ids", help="Comma-separated WP IDs")] = None,
    limit: Annotated[Optional[int], typer.Option(help="Sanitize at most N payloads")] = None,
    force: Annotated[bool, typer.Option(help="Re-sanitize even if a sanitized payload already exists")] = False,
    model: Annotated[Optional[str], typer.Option(help="Override the Claude model")] = None,
) -> None:
    """Call Claude to redact sensitive content and write sanitized payloads."""
    import anthropic

    from migrate_calendar.sanitize import (
        detect_drive_urls,
        sanitize_description,
    )

    _setup_logging()
    settings = _load_settings()
    if not settings.anthropic_api_key:
        err_console.print("ANTHROPIC_API_KEY is not set in .env. Add it before running sanitize.")
        raise typer.Exit(2)

    SANITIZED_DIR.mkdir(parents=True, exist_ok=True)
    wp_ids = _iter_sanitize_candidates(_sanitize_target_ids(pilot, event_ids), limit)
    if not wp_ids:
        console.print("No payloads to sanitize.")
        return

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    chosen_model = model or settings.sanitize_model

    processed = 0
    for wp_id in wp_ids:
        source = PAYLOADS_DIR / f"{wp_id}.json"
        target = SANITIZED_DIR / f"{wp_id}.json"
        if not source.exists():
            err_console.print(f"  [yellow]skip[/yellow] wp:{wp_id}: no source payload")
            continue
        if target.exists() and not force:
            continue

        payload = json.loads(source.read_text())
        original = payload.get("description_md") or ""
        drive_urls = detect_drive_urls(original)

        directives: list[dict] = []
        if drive_urls:
            try:
                directives = _resolve_event_directives(drive_urls)
            except (KeyError, ValueError, FileNotFoundError) as e:
                err_console.print(
                    f"  [yellow]skip[/yellow] wp:{wp_id}: {e}. "
                    "Run `migrate sanitize artifacts` and fill in the missing entry."
                )
                continue

        try:
            result = sanitize_description(
                original,
                client=client,
                model=chosen_model,
                drive_directives=directives or None,
            )
        except Exception as e:
            err_console.print(f"  [red]failed[/red] wp:{wp_id}: {e}")
            continue

        payload["description_md"] = result.sanitized_description_md
        payload["_sanitize_meta"] = {
            "model": result.model,
            "redactions": result.redactions,
            "sanitized_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "drive_url_decisions": [
                {"url": d["url"], "decision": d["decision"]} for d in directives
            ],
        }
        target.write_text(json.dumps(payload, indent=2))
        processed += 1
        before = len(original)
        after = len(result.sanitized_description_md)
        red_summary = ", ".join(result.redactions) if result.redactions else "none"
        console.print(
            f"  wp:{wp_id} [green]✓[/green] ({before}→{after} chars; redactions: {red_summary})"
        )

    console.print(f"[green]Sanitized {processed} payload(s).[/green]")


@sanitize_app.callback(invoke_without_command=True)
def sanitize_default(
    ctx: typer.Context,
    pilot: Annotated[bool, typer.Option(help="Restrict to auto-picked pilot events")] = False,
    event_ids: Annotated[Optional[str], typer.Option("--event-ids", help="Comma-separated WP IDs")] = None,
    limit: Annotated[Optional[int], typer.Option(help="Process at most N payloads")] = None,
    force: Annotated[bool, typer.Option(help="Re-sanitize even if sanitized payloads already exist")] = False,
    model: Annotated[Optional[str], typer.Option(help="Override the Claude model")] = None,
) -> None:
    """Chained flow: refresh artifact index → apply (stops if any URL is unresolved)."""
    if ctx.invoked_subcommand is not None:
        return
    sanitize_artifacts()
    index = _load_artifact_index()
    unresolved = [e for e in index if (e.get("decision") or "unset") == "unset"]
    if unresolved:
        err_console.print(
            f"[yellow]{len(unresolved)} Drive URL(s) still have decision=unset.[/yellow] "
            f"Edit {DRIVE_ARTIFACTS_INDEX} and fill in each decision before re-running."
        )
        raise typer.Exit(1)
    sanitize_apply(pilot=pilot, event_ids=event_ids, limit=limit, force=force, model=model)


def _resolve_payload_file(wp_id: int, *, allow_unsanitized: bool) -> Optional[Path]:
    sanitized = SANITIZED_DIR / f"{wp_id}.json"
    if sanitized.exists():
        return sanitized
    if allow_unsanitized:
        raw = PAYLOADS_DIR / f"{wp_id}.json"
        return raw if raw.exists() else None
    return None


def _load_one(
    wp_id: int,
    luma: LumaClient,
    db: MappingDB,
    settings: Settings,
    *,
    allow_unsanitized: bool = False,
) -> None:
    payload_file = _resolve_payload_file(wp_id, allow_unsanitized=allow_unsanitized)
    if not payload_file:
        sanitized = SANITIZED_DIR / f"{wp_id}.json"
        raw = PAYLOADS_DIR / f"{wp_id}.json"
        if raw.exists() and not sanitized.exists():
            msg = f"No sanitized payload at {sanitized}. Run `migrate sanitize` or pass --allow-unsanitized."
        else:
            msg = f"No payload file at {raw}"
        db.mark_event_failed(wp_id, msg)
        err_console.print(f"  [red]missing payload[/red] wp:{wp_id}: {msg}")
        return

    payload = json.loads(payload_file.read_text())
    try:
        payload.pop("_sanitize_meta", None)
        host_specs = payload.pop("_hosts", []) or []
        source_image_url = payload.pop("_source_image_url", None)
        if source_image_url:
            image_path = _find_image_path(wp_id)
            if image_path and image_path.exists():
                content_type = _guess_content_type(image_path)
                cdn_url = luma.upload_image(image_path, content_type=content_type)
                payload["cover_url"] = cdn_url

        result = luma.create_event(payload)
        event_id = result["api_id"]
        # Luma's create-event response only returns api_id, not the public URL.
        # Round-trip through /v1/event/get to grab url for redirect/CSV generation.
        luma_url = result.get("url") or ""
        if not luma_url:
            try:
                fetched = luma.get_event(event_id)
                ev = fetched.get("event") or fetched
                luma_url = ev.get("url") or ""
            except Exception as e:
                err_console.print(f"  [yellow]url fetch failed wp:{wp_id}[/yellow]: {e}")
        db.mark_event_migrated(
            wp_post_id=wp_id,
            luma_event_api_id=event_id,
            luma_url=luma_url,
        )
        logging.getLogger(__name__).info("migrated wp=%s luma=%s", wp_id, event_id)

        _apply_post_create_side_effects(
            luma=luma,
            wp_id=wp_id,
            event_id=event_id,
            host_specs=host_specs,
            settings=settings,
        )
    except Exception as e:
        db.mark_event_failed(wp_id, str(e))
        err_console.print(f"  [red]failed[/red] wp:{wp_id}: {e}")


def _apply_post_create_side_effects(
    *,
    luma: LumaClient,
    wp_id: int,
    event_id: str,
    host_specs: list[dict],
    settings: Settings,
) -> None:
    """Best-effort: apply tag and add hosts after a successful event creation.

    Failures are logged but do not fail the event (which is already created).
    """
    log = logging.getLogger(__name__)

    # 1. Tag
    tag = (settings.luma_event_tag or "").strip()
    if tag:
        try:
            luma.apply_event_tag(tag=tag, event_api_ids=[event_id])
        except Exception as e:
            log.warning("tag-apply failed wp=%s luma=%s tag=%s: %s", wp_id, event_id, tag, e)
            err_console.print(
                f"  [yellow]tag-apply failed[/yellow] wp:{wp_id}: {e} (event still created)"
            )

    # 2. Hosts: instructors from WP + additional hosts from settings.
    extras = [
        e.strip()
        for e in (settings.luma_additional_hosts or "").split(",")
        if e.strip()
    ]
    host_queue: list[dict] = list(host_specs)
    existing_emails = {h["email"].lower() for h in host_queue}
    for extra_email in extras:
        if extra_email.lower() not in existing_emails:
            host_queue.append({"email": extra_email, "access_level": "manager"})
            existing_emails.add(extra_email.lower())

    for host in host_queue:
        try:
            luma.add_event_host(
                event_id=event_id,
                email=host["email"],
                name=host.get("name"),
                access_level=host.get("access_level", "manager"),
            )
        except Exception as e:
            log.warning(
                "host-add failed wp=%s luma=%s email=%s: %s",
                wp_id, event_id, host["email"], e,
            )
            err_console.print(
                f"  [yellow]host-add failed[/yellow] wp:{wp_id} email={host['email']}: {e}"
            )


def _find_image_path(wp_id: int) -> Optional[Path]:
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        path = IMAGES_DIR / f"{wp_id}{ext}"
        if path.exists():
            return path
    return None


def _guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
    }.get(suffix, "image/jpeg")


# ---------- inspect (debug helper) ----------


@app.command()
def inspect(
    wp_id: Annotated[int, typer.Argument(help="WP event ID to introspect on Luma")],
) -> None:
    """Fetch the Luma event for a migrated wp_id and dump the raw JSON.

    Useful for reverse-engineering field shapes (registration_questions, hosts, tags, etc.).
    """
    _setup_logging()
    settings = _load_settings()
    db = MappingDB(DB_PATH)
    try:
        row = db.get_event(wp_id)
        if not row or not row.luma_event_api_id:
            err_console.print(f"wp:{wp_id} has no Luma api_id in the DB.")
            raise typer.Exit(1)
        with LumaClient(
            api_key=settings.luma_api_key,
            calendar_api_id=settings.luma_calendar_api_id,
        ) as luma:
            body = luma.get_event(row.luma_event_api_id)
        console.print_json(data=body)
    finally:
        db.close()


# ---------- status ----------


@app.command()
def status() -> None:
    """Print migration progress."""
    db = MappingDB(DB_PATH)
    try:
        counts = db.event_counts()
        smoke = db.smoke_test_passed()
    finally:
        db.close()

    table = Table(title="Migration status")
    table.add_column("Status")
    table.add_column("Count", justify="right")
    for key in ("pending", "migrated", "failed"):
        table.add_row(key, str(counts.get(key, 0)))
    table.add_row("[dim]total[/dim]", str(sum(counts.values())))
    console.print(table)
    console.print(f"Smoke test passed: {'[green]yes[/green]' if smoke else '[red]no[/red]'}")


# ---------- redirects ----------


@app.command()
def redirects(
    output: Annotated[Path, typer.Option(help="CSV output path")] = Path("redirects.csv"),
) -> None:
    """Emit CSV of old_url,new_url for the WordPress Redirection plugin."""
    events_file = EXPORT_DIR / "events.json"
    if not events_file.exists():
        err_console.print("Run `migrate extract` first.")
        raise typer.Exit(1)

    events = {int(e["id"]): e for e in json.loads(events_file.read_text())}
    db = MappingDB(DB_PATH)
    try:
        with output.open("w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["old_url", "new_url"])
            for wp_id, luma_url in db.iter_migrated_urls():
                event = events.get(wp_id)
                if event and event.get("url") and luma_url:
                    writer.writerow([event["url"], luma_url])
    finally:
        db.close()
    console.print(f"Wrote [green]{output}[/green]")


# ---------- future-attendees ----------


@app.command(name="future-attendees")
def future_attendees(
    output: Annotated[Path, typer.Option(help="CSV output path")] = Path("future-attendees.csv"),
) -> None:
    """Emit a CSV of registrants for every upcoming event (for comms hand-off)."""
    import html
    from zoneinfo import ZoneInfo

    events_file = EXPORT_DIR / "events.json"
    if not events_file.exists():
        err_console.print("Run `migrate extract` first.")
        raise typer.Exit(1)

    settings = _load_settings()
    local_tz = ZoneInfo(settings.default_timezone)
    now = datetime.now(timezone.utc)
    events = {int(e["id"]): e for e in json.loads(events_file.read_text())}

    rows: list[tuple[datetime, list[str]]] = []
    db = MappingDB(DB_PATH)
    try:
        for path in sorted(PAYLOADS_DIR.glob("*.json")):
            wp_id = int(path.stem)
            payload = json.loads(path.read_text())
            start_at = datetime.strptime(
                payload["start_at"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
            if start_at < now:
                continue

            rsvp_path = RSVPS_DIR / f"{wp_id}.json"
            if not rsvp_path.exists():
                continue
            rsvps_data = json.loads(rsvp_path.read_text())
            if not rsvps_data:
                continue

            event_row = db.get_event(wp_id)
            if not event_row or event_row.status != "migrated":
                continue

            event = events.get(wp_id) or {}
            # WP serves titles with HTML entities (&#8211;, &#038; etc.) — decode for ops.
            title = html.unescape(event.get("title") or payload.get("name") or "")
            wp_url = event.get("url") or ""
            luma_url = event_row.luma_url or ""
            start_local = start_at.astimezone(local_tz).isoformat()

            for r in rsvps_data:
                email = (r.get("email") or "").strip().lower()
                if not email:
                    continue
                name = (r.get("name") or "").strip()
                rows.append((
                    start_at,
                    [email, name, str(wp_id), title, start_local, wp_url, luma_url],
                ))
    finally:
        db.close()

    rows.sort(key=lambda x: x[0])

    with output.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "email", "name", "wp_event_id", "event_title",
            "event_start_local", "wp_url", "luma_url",
        ])
        for _, row in rows:
            writer.writerow(row)

    unique_emails = {row[0] for _, row in rows}
    console.print(
        f"Wrote [green]{output}[/green] — {len(rows)} rows across "
        f"{len({row[2] for _, row in rows})} events ({len(unique_emails)} unique emails)"
    )


# ---------- rsvps ----------


@app.command()
def rsvps(
    dry_run: Annotated[bool, typer.Option(help="Print RSVPs that would be added, no API calls")] = False,
    allowlist_only: Annotated[bool, typer.Option(help="Only submit guests whose email is in test-emails.txt")] = True,
    pilot: Annotated[bool, typer.Option(help="Restrict to the auto-picked pilot events (same IDs as `load --pilot`)")] = False,
    event_ids: Annotated[Optional[str], typer.Option("--event-ids", help="Comma-separated WP event IDs to restrict to")] = None,
    past_only: Annotated[bool, typer.Option(help="Only RSVP to events whose start_at is before now")] = False,
    future_only: Annotated[bool, typer.Option(help="Only RSVP to events whose start_at is in the future")] = False,
    send_emails: Annotated[bool, typer.Option(help="Let Luma send the actual invite email to each guest (CAUTION: requires --allowlist-only)")] = False,
) -> None:
    """Push RSVPs to Luma. Requires successful smoke-test.

    Past events ALWAYS receive `send_emails=False`, regardless of the flag —
    invite emails for events that already happened make no sense.
    """
    _setup_logging()
    settings = _load_settings()
    db = MappingDB(DB_PATH)

    try:
        if not db.smoke_test_passed():
            err_console.print(
                "Smoke test not passed. Run `migrate smoke-test` and `migrate smoke-test-confirm` first."
            )
            raise typer.Exit(1)

        scope_flags = sum(int(x) for x in (bool(pilot), bool(event_ids), past_only, future_only))
        if scope_flags > 1:
            err_console.print(
                "Pass at most one of --pilot, --event-ids, --past-only, --future-only."
            )
            raise typer.Exit(2)

        now = datetime.now(timezone.utc)
        past_ids, future_ids = _split_payloads_by_start(now)

        target_ids: Optional[set[int]] = None
        if pilot:
            target_ids = set(_auto_pick_pilot_ids())
        elif event_ids:
            target_ids = {int(x) for x in event_ids.split(",") if x.strip()}
        elif past_only:
            target_ids = past_ids
        elif future_only:
            target_ids = future_ids

        allowlist = _load_test_emails() if allowlist_only else None
        if allowlist_only and not allowlist:
            err_console.print(
                "Allowlist mode requested but ./test-emails.txt is empty. "
                "Pass --no-allowlist-only to disable (CAUTION: real guests)."
            )
            raise typer.Exit(1)

        if not dry_run and not allowlist_only:
            console.print(
                "[bold red]Running WITHOUT allowlist — real guests will be added.[/bold red]"
            )
            if not typer.confirm("Proceed?", default=False):
                raise typer.Exit(1)

        # `--send-emails --no-allowlist-only` is only valid when scoped to
        # --future-only (the documented Phase-B flow for inviting real upcoming
        # attendees). Without --future-only we'd risk mass-mailing every guest
        # in the cache, including past-event attendees if the per-event
        # auto-suppress somehow regressed.
        if send_emails and not allowlist_only and not future_only:
            err_console.print(
                "[bold red]--send-emails --no-allowlist-only requires --future-only[/bold red] "
                "(refusing to mass-email past or unscoped attendees)."
            )
            raise typer.Exit(2)
        # Only prompt when emails will actually go out: --send-emails alone is
        # silent for past events because of the per-event auto-suppress below.
        # Skip the prompt when every targeted event is in the past.
        scope_has_future = (
            (target_ids is None and bool(future_ids))
            or (target_ids is not None and bool(target_ids & future_ids))
        )
        if send_emails and not dry_run and scope_has_future:
            target_label = (
                f"{sorted(allowlist or [])}"
                if allowlist_only
                else f"every future-event registrant ({len(future_ids)} events)"
            )
            console.print(
                f"[bold yellow]Luma WILL send invite emails to {target_label}.[/bold yellow]"
            )
            if not typer.confirm("Proceed?", default=False):
                raise typer.Exit(1)

        with LumaClient(
            api_key=settings.luma_api_key,
            calendar_api_id=settings.luma_calendar_api_id,
        ) as luma:
            total_added = 0
            for rsvp_file in sorted(RSVPS_DIR.glob("*.json")):
                wp_id = int(rsvp_file.stem)
                if target_ids is not None and wp_id not in target_ids:
                    continue
                event_row = db.get_event(wp_id)
                if not event_row or event_row.status != "migrated":
                    continue

                rsvps_data = json.loads(rsvp_file.read_text())
                guests = []
                for r in rsvps_data:
                    email = (r.get("email") or "").strip().lower()
                    if not email:
                        continue
                    if allowlist and email not in allowlist:
                        continue
                    db.upsert_rsvp_pending(wp_id, email, name=r.get("name"))
                    guests.append({"email": email, "name": r.get("name") or ""})

                if not guests:
                    continue

                # Per-event email auto-suppress: even if --send-emails was
                # passed, never mail past-event attendees about an event that
                # already happened. Future events honor the flag.
                is_past = wp_id in past_ids
                effective_send = send_emails and not is_past

                if dry_run:
                    suffix = " (silenced — past event)" if is_past and send_emails else ""
                    console.print(f"  wp:{wp_id} → would add {len(guests)} guest(s){suffix}")
                else:
                    try:
                        luma.add_guests(
                            event_api_id=event_row.luma_event_api_id,
                            guests=guests,
                            send_emails=effective_send,
                            confirm_safety=effective_send,
                        )
                        for g in guests:
                            db.mark_rsvp_added(wp_id, g["email"])
                        total_added += len(guests)
                    except LumaEmailSafetyError as e:
                        err_console.print(f"[red]email safety error[/red]: {e}")
                        raise typer.Exit(2)
                    except Exception as e:
                        for g in guests:
                            db.mark_rsvp_failed(wp_id, g["email"], str(e))
                        err_console.print(f"  [red]failed[/red] wp:{wp_id}: {e}")

            console.print(f"[green]Added {total_added} guest(s).[/green]")
    finally:
        db.close()


if __name__ == "__main__":
    app()
