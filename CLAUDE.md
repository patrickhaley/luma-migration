# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

One-shot migration tool moving events from WordPress (The Events Calendar plugin family) to Luma.com. Python 3.11, Typer CLI, httpx, pydantic-settings, SQLite state.

## Commands

```bash
uv venv --python 3.11 && uv pip install -e ".[dev]"

pytest                                    # full suite
pytest tests/test_transform.py -v         # single file
pytest tests/test_transform.py::test_name # single test

.venv/bin/migrate <command>               # CLI entrypoint (see README for full workflow)
.venv/bin/migrate status                  # current migration state
```

Tests use `respx` / `pytest-httpx` for HTTP mocking. Transform logic is TDD'd against realistic TEC REST fixtures.

## Architecture

Pipeline is **stage-gated** — each CLI command persists its output to disk/SQLite so the next stage can resume independently:

1. `extract` — pulls WordPress data into `./export/` (events.json, venues.json, organizers.json, images/, rsvps/). Idempotent; `--force` to re-fetch.
2. `transform` — pure function `wp_event_to_luma_payload()` converts cached WP events → Luma `create-event` payloads written to `./export/payloads/<wp_id>.json`. Also seeds `migration.db` with `pending` rows.
3. `sanitize` — Claude rewrites `description_md` and emits `./export/payloads-sanitized/<wp_id>.json`. **Gates `load`** — `load` refuses unsanitized payloads unless `--allow-unsanitized`. Three sub-commands: `artifacts`, `status`, `apply`. The default `migrate sanitize` runs the chained flow.
4. `smoke-test` / `smoke-test-confirm` — **mandatory safety gate for `rsvps` only**, recorded in the `meta` table of `migration.db`. Not required for `load`.
5. `load` — reads sanitized payloads, uploads cover images, creates Luma events, applies tag + hosts post-create, records mapping in SQLite. Modes: `--dry-run`, `--pilot` (1 past + 1 future), `--limit N`, `--retry-failed`, `--reset-pilot`, `--allow-unsanitized`.
6. `rsvps` — replays cached RSVPs. `--allowlist-only` (default) restricts to emails in `./test-emails.txt`. `--send-emails` requires allowlist on; gated.
7. `redirects` — emits `old_url,new_url` CSV for the WP Redirection plugin.
8. `inspect <wp_id>` — debug aid; dumps Luma's stored event JSON for reverse-engineering field shapes (registration questions, tags, hosts).

### Key modules

- [src/migrate_calendar/cli.py](src/migrate_calendar/cli.py) — Typer app. All stage orchestration, progress rendering, gate enforcement, and post-create side effects (tag + hosts via separate Luma endpoints) live here.
- [src/migrate_calendar/wordpress.py](src/migrate_calendar/wordpress.py) — TEC REST client. **Important:** TEC's public events endpoint hides past events. `list_all_event_ids()` works around this by taking the union of `wp/v2/tribe_events` (live posts) and `tribe/tickets/v1/tickets` (which references past event post IDs). Changing this will silently drop historical events from the migration.
- [src/migrate_calendar/luma.py](src/migrate_calendar/luma.py) — Luma public API client. **Email-safety invariant**: `add_guests` requires BOTH `send_emails=True` AND `confirm_safety=True` to actually send notifications. A single-parameter mistake raises `LumaEmailSafetyError`. Preserve this double-key pattern in any new guest-affecting method. Also exposes `apply_event_tag`, `add_event_host`, `get_event` (for `inspect`), and `LumaAPIError` (subclass of `httpx.HTTPStatusError`) which preserves the response body in its message.
- [src/migrate_calendar/transform.py](src/migrate_calendar/transform.py) — pure, no I/O. Handles HTML→Markdown, TEC's quirks (venue = `[]` when unset; meeting URLs spread across `meetings.{provider}.url` / `virtual_url` / `website`), slug normalization with wp_id suffix to dodge Luma's deleted-event slug grace period, and instructor-email derivation. Any `_`-prefixed key in the payload is stripped before sending to Luma (see `LumaClient.create_event`); used for `_source_image_url`, `_hosts`, `_sanitize_meta`, `_skip_reason`.
- [src/migrate_calendar/sanitize.py](src/migrate_calendar/sanitize.py) — Claude-based description rewriter with three layers of safety: degeneracy detection (repetition-loop check), fidelity check (≥50% source-token overlap required), and a deterministic regex fallback when both retries fail. Post-process steps strip exotic whitespace, collapse bullet-list artifacts, and force canonical proper-noun capitalization. Provenance footer is split off before Claude sees the input and reattached verbatim.
- [src/migrate_calendar/db.py](src/migrate_calendar/db.py) — `MappingDB` (SQLite). Three tables: `event_mapping`, `rsvp_mapping`, `meta`. The `meta` row `smoke_test_passed_at` is the rsvps gate.
- [src/migrate_calendar/config.py](src/migrate_calendar/config.py) — `Settings` via pydantic-settings from `.env`. New env-driven knobs: `SANITIZE_MODEL`, `LUMA_TINT_COLOR`, `LUMA_EVENT_TAG`, `LUMA_ADDITIONAL_HOSTS`.

### Invariants to preserve

- Events are created with `reminders_disabled=True` and `show_guest_list=False` during migration. Past events get `visibility="private"`; future get `"public"`.
- `status == "trash"` events are marked `_skip_reason="wp_status_trash"` in the payload — loader must skip these.
- Provenance footer is appended to every `description_md` with a link back to the original WP URL. Don't remove — it's how stakeholders verify round-trips. Sanitize **must not** send the footer to Claude (split + reattach pattern in `sanitize.py`).
- Slug must end with `-<wp_id>` for collision avoidance against Luma's deleted-event slug retention. Length capped at 50 chars (Luma's limit).
- Hosts go through `/v1/event/hosts/create` after event creation, NOT in the create payload (Luma silently ignores `hosts` on create). Tag application similarly post-create.
- Email-safety double-key invariant: never bypass for any new guest-affecting code path.
- Re-runs must remain idempotent across all stages. Use `ON CONFLICT DO NOTHING/UPDATE` patterns in `db.py` rather than pre-checks.
