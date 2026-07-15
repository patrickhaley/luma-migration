# The Events Calendar → Luma Migration

Migration from The Events Calendar WordPress calendar to Luma.

A one-shot CLI that extracts events from a WordPress site running The Events Calendar
(and its Pro/Tickets add-ons), transforms them into Luma `create-event` payloads,
optionally rewrites descriptions with Claude to redact sensitive content, and loads
them into a Luma calendar — including cover images, hosts, tags, and RSVPs. Each stage
persists its output to disk/SQLite so the pipeline can be resumed independently at any
point.

## Setup

```bash
uv venv --python 3.11
uv pip install -e ".[dev]"
cp .env.example .env   # fill in the secrets
```

`.env` fields:

| Var | Required | Notes |
|---|---|---|
| `WP_BASE_URL` | yes | e.g. `https://your-wp-site.com` |
| `WP_USERNAME` | yes | WordPress user (account with `edit_posts` or higher) |
| `WP_APP_PASSWORD` | yes | Generated in WP: Users → Profile → Application Passwords |
| `LUMA_API_KEY` | yes | From Luma developer dashboard |
| `LUMA_CALENDAR_API_ID` | yes | Target calendar's `api_id` |
| `ANTHROPIC_API_KEY` | sanitize only | Required only for `migrate sanitize`. |
| `SANITIZE_MODEL` | no | Defaults to `claude-sonnet-4-6`. Override per-run with `--model`. |
| `LUMA_TINT_COLOR` | no | Hex tint applied to every event. Defaults to `#6B7280` (neutral gray). Blank to inherit calendar default. |
| `LUMA_EVENT_TAG` | no | Tag applied to each migrated event after creation. Defaults to `migrated`. Blank to disable. |
| `LUMA_ADDITIONAL_HOSTS` | no | Comma-separated emails added as managers to every event alongside the WP-derived instructor host(s). Blank by default — set explicitly only if you want every migrated event co-hosted by specific people. |
| `DEFAULT_TIMEZONE` | no | Defaults to `Australia/Brisbane`. |
| `RATE_LIMIT_PER_SECOND` | no | Defaults to 3. |

## Migration workflow

Run the stages in this order. Each stage hands off to the next; re-runs are idempotent.

### 1. Extract

```bash
.venv/bin/migrate extract
```

Pulls all events (including past/trashed) from WordPress into `./export/`. Downloads cover images. Caches RSVPs for every non-trash event (past + future).

```
./export/
├── events.json
├── venues.json
├── organizers.json
├── images/<wp_id>.<ext>
└── rsvps/<wp_id>.json
```

Re-runs are no-ops. Use `--force` to re-fetch.

### 2. Transform

```bash
.venv/bin/migrate transform
```

Pure-function conversion of cached WP events into Luma `create-event` payloads. Writes `./export/payloads/<wp_id>.json`. Populates `migration.db` with pending entries. Skips events in `trash` status.

What the transform produces per event:

- Standard Luma fields: `name`, `slug`, `start_at`, `end_at`, `timezone`, `description_md`, `visibility` (private for past events, public for future), `reminders_disabled: true`, `show_guest_list: false`.
- `registration_questions`: a single required `company` question labelled "Which franchise do you work for?" with `collect_job_title: true`.
- `tint_color`: from `LUMA_TINT_COLOR` (defaults to `#6B7280`).
- `_hosts`: instructors derived from the TEC `Instructor` custom field, with emails inferred as `first.last@<your-wp-domain>` (the domain is taken from `WP_BASE_URL`). Stored in a private key (stripped before send) and applied via the `/v1/event/hosts/create` endpoint after event creation.
- `_source_image_url`: marker for the loader to upload the cover image.

#### Slug uniqueness

Slugs are normalized to ≤ 50 chars (Luma's cap) and always suffixed with the WordPress post ID, e.g. `franchise-owners-monthly-coaching-onl-9442`. The `-<wp_id>` suffix is the collision guard: Luma retains slugs from deleted events for some grace period, so reusing the bare WP slug would 400 on retry. The wp_id makes every slug unique on our side.

### 3. Sanitize

Rewrites `description_md` via Claude to redact Google Meet / Zoom / Teams / Webex URLs, email addresses, phone numbers, and the old WordPress "click Going then Add to Calendar" instruction blocks. Also lightly rewrites prose for clarity and brevity. Writes `./export/payloads-sanitized/<wp_id>.json`. Idempotent — re-runs skip already-sanitized events unless `--force`.

The sanitize stage **gates the load stage** — `load` refuses to run on events without a sanitized payload (override with `--allow-unsanitized` if you really need to publish raw).

#### Step 1 — bootstrap the Drive artifact index

```bash
.venv/bin/migrate sanitize artifacts
```

Scans every payload's description for Google Drive / Docs / Sheets URLs and writes `./export/drive-artifacts/index.json` — one entry per **unique** URL. Re-runnable: existing decisions and content files are preserved.

#### Step 2 — fill in each entry by hand

Open `./export/drive-artifacts/index.json` and for each URL set `decision` to one of:

- `paste` — the Drive file IS the description (one-pagers, summaries, PDFs whose contents you've pasted or AI-summarized). Claude integrates the content into the event description and strips the link. Create `./export/drive-artifacts/<slug>.md` with the text.
- `keep-link` — the Drive file is a genuine resource attendees should open (workbooks, templates). Claude keeps the link. Optionally create `<slug>.md` with a one-paragraph blurb Claude can use as a label. Tighten Drive sharing to "anyone at your organization's domain" separately if needed.
- `drop` — internal/stale/irrelevant. Claude strips the link with no replacement.

Then verify:

```bash
.venv/bin/migrate sanitize status
```

Prints resolved/unresolved counts and flags any `paste` entries missing content.

#### Step 3 — run the apply pass

```bash
.venv/bin/migrate sanitize               # refresh index, then apply to all events
.venv/bin/migrate sanitize apply --pilot # just the auto-picked pilot events
.venv/bin/migrate sanitize apply --event-ids 9442,9938
.venv/bin/migrate sanitize apply --limit 10
.venv/bin/migrate sanitize apply --force # re-sanitize already-done events
.venv/bin/migrate sanitize apply --model claude-opus-4-7  # one-off model override
```

For events with Drive links, every URL is resolved through the index; per-URL `decision` and `content` flow through to Claude as a structured `drive_directives` block. Events with any unresolved URL are skipped with a clear error.

#### Quality safety net

Sanitization has three layers of automatic protection against bad model output:

1. **Degeneracy detection** — if Claude collapses into a repetition loop (same 25-char window appearing 8+ times), the run is rejected and retried.
2. **Fidelity check** — output must share at least 50% of the source's significant tokens. Below that, Claude is hallucinating a different topic entirely; rejected and retried.
3. **Regex fallback** — if both retries fail, the tool falls back to a deterministic rule-based sanitizer that strips the same redaction categories without any model rewriting. Output isn't prose-polished, but it's guaranteed faithful to the source.

Post-process cleanup runs on every output regardless of which path produced it: strips zero-width spaces, collapses bullet-list blank-line artifacts, enforces a canonical proper-noun dictionary (`Acme Homes`, `Franchise Owner`, `Sales Manager`, etc. — customize the illustrative list in `src/migrate_calendar/sanitize.py` for your own organization's brand/role names). The provenance footer is split off before Claude sees the input and reattached verbatim, so it's never re-cased or reformatted.

### 4. Smoke test (only required if you plan to run RSVPs)

If you're publishing events but skipping RSVP migration, you can skip this step.

Create `./test-emails.txt` with one email per line, starting with your own:

```
you@example.com
```

Then:

```bash
.venv/bin/migrate smoke-test
```

Creates one throwaway Luma event and adds you as a guest with the default email-suppression flag. Check your inbox and confirm **no email arrived**.

If silent, confirm the pass:

```bash
.venv/bin/migrate smoke-test-confirm
```

Then delete the test event in the Luma UI. RSVP operations refuse to run until this gate is cleared.

### 5. Dry run

```bash
.venv/bin/migrate load --dry-run
```

Writes `./export/dry-run-payloads.jsonl` — one Luma payload per line. Inspect before making real API calls.

### 6. Pilot

```bash
.venv/bin/migrate load --pilot
```

Migrates exactly 1 past + 1 future event (auto-picked by date). Stops. Review on Luma. If transform logic needs changing, edit, re-run `transform`, then retry:

```bash
.venv/bin/migrate load --pilot --reset-pilot
```

Or target specific IDs:

```bash
.venv/bin/migrate load --pilot --pilot-ids 9442,9938
```

### 7. Small batch

```bash
.venv/bin/migrate load --limit 10
```

Final spot-check before bulk.

### 8. Full run

```bash
.venv/bin/migrate load
```

Migrates all remaining pending events. ~15–20 min at the default rate limit. Re-runnable on failures:

```bash
.venv/bin/migrate load --retry-failed
```

After each successful event creation the loader applies three best-effort side effects:

1. **Tag**: applies `LUMA_EVENT_TAG` (default `migrated`) via `/v1/calendar/event-tags/apply`. Tag is auto-created if it doesn't already exist.
2. **Hosts**: adds each instructor from `_hosts` plus every email in `LUMA_ADDITIONAL_HOSTS` as managers via `/v1/event/hosts/create`.
3. The event itself stays `migrated` in the DB even if tag/host application fails — failures log a yellow warning and continue.

### 9. RSVPs

Two-phase flow recommended for production:

**Phase A — past events (record preservation, no emails):**

```bash
.venv/bin/migrate rsvps --past-only --dry-run         # eyeball the count
.venv/bin/migrate rsvps --past-only --no-allowlist-only  # add real past attendees, silently
```

**Phase B — future events (real invites, only after ops comms have gone out):**

```bash
.venv/bin/migrate rsvps --future-only --dry-run                          # preview
.venv/bin/migrate rsvps --future-only --no-allowlist-only --send-emails  # invite real future guests
```

Other useful invocations:

```bash
.venv/bin/migrate rsvps --pilot               # only the 2 pilot events (for validation)
.venv/bin/migrate rsvps --event-ids 9442,9938 # explicit ID list
.venv/bin/migrate rsvps                       # allowlist-only by default, all events
.venv/bin/migrate rsvps --pilot --send-emails # send to test-emails.txt only
```

Behavior:

- Scope flags `--pilot`, `--event-ids`, `--past-only`, `--future-only` are mutually exclusive (at most one).
- `--allowlist-only` (default true) only submits guests whose email is in `test-emails.txt`.
- **Past-event email auto-suppress:** any event whose `start_at` is in the past is forced to `send_emails=False`, regardless of the `--send-emails` flag. This guarantee is enforced per-event inside the loop, not just at the CLI surface.
- `--send-emails --no-allowlist-only` is rejected unless `--future-only` is also set — prevents accidentally mass-mailing across the whole cache.
- The `--send-emails` confirmation prompt is skipped when scope is past-only (since no emails will go out).

### 10. Redirects

```bash
.venv/bin/migrate redirects --output redirects.csv
```

Emits CSV of `old_url,new_url` pairs for the WordPress Redirection plugin.

## Status and inspection

```bash
.venv/bin/migrate status            # counts of pending/migrated/failed + smoke-test status
.venv/bin/migrate inspect <wp_id>   # dump the live Luma JSON for a migrated event (debug aid)
```

`inspect` is useful for reverse-engineering Luma field shapes — useful when you've configured something via the UI (e.g. registration questions, hosts, tags) and want to see the canonical JSON Luma stores.

## Production migration runbook (events only, no RSVPs)

End-to-end steps for a clean production run, assuming all test events have been deleted from Luma:

```bash
# 1. Confirm clean local state
.venv/bin/migrate status   # expect N pending (matches your extract run), 0 migrated/failed
# If dirty, reset:
rm -f migration.db migration.log
.venv/bin/migrate transform

# 2. Verify Drive artifacts are fully resolved
.venv/bin/migrate sanitize status

# 3. Sanitize all events (~45 min, walk away)
.venv/bin/migrate sanitize apply

# 4. Spot-check a few sanitized outputs at random
ls export/payloads-sanitized | shuf | head -3 | while read f; do
  echo "===== $f ====="
  python3 -c "import json; print(json.load(open('export/payloads-sanitized/$f'))['description_md'])"
done

# 5. Dry run (optional but recommended)
.venv/bin/migrate load --dry-run
head -3 export/dry-run-payloads.jsonl

# 6. Real load
.venv/bin/migrate load

# 7. Verify
.venv/bin/migrate status
sqlite3 migration.db "SELECT wp_post_id, last_error FROM event_mapping WHERE status='failed';"

# 8. If any 'URL is already taken' failures (Luma holding deleted-event slugs), bump and retry:
python3 <<'PY'
import json, sqlite3
from pathlib import Path
conn = sqlite3.connect('migration.db')
failed = conn.execute("SELECT wp_post_id FROM event_mapping WHERE status='failed' AND last_error LIKE '%URL is already taken%'").fetchall()
for (wp,) in failed:
    p = Path(f'export/payloads-sanitized/{wp}.json')
    d = json.loads(p.read_text())
    d['slug'] = f"{d['slug'][:45].rstrip('-')}-prod"
    p.write_text(json.dumps(d, indent=2))
    print(f'wp:{wp} bumped slug to {d["slug"]}')
PY
.venv/bin/migrate load --retry-failed
```

RSVPs are run as a separate step once attendee comms strategy is decided. Recommended two-phase flow:

```bash
# Phase A — past events, silent (record preservation)
.venv/bin/migrate rsvps --past-only --dry-run
.venv/bin/migrate rsvps --past-only --no-allowlist-only

# Phase B — future events, real invites (only after ops comms are out)
.venv/bin/migrate rsvps --future-only --dry-run
.venv/bin/migrate rsvps --future-only --no-allowlist-only --send-emails
```

Past events always have emails forced off, regardless of `--send-emails`.

## Development

```bash
pytest                       # full suite
pytest tests/test_transform.py -v
pytest tests/test_sanitize.py::test_sanitize_falls_back_to_regex_on_low_fidelity
```

All transform logic is TDD'd against realistic TEC REST fixtures. HTTP clients use `respx` for request mocking. The Anthropic SDK is mocked at the `messages.create` boundary in sanitize tests.

## Safety design

- **Email safety (double key)**: `LumaClient.add_guests` requires BOTH `send_emails=True` AND `confirm_safety=True` to actually send notifications. A single-parameter mistake raises `LumaEmailSafetyError`. Preserved in any guest-affecting method.
- **Smoke-test gate**: `rsvps` refuses to run until a recorded smoke-test pass exists in `migration.db`. Cleared via `migrate smoke-test` + `migrate smoke-test-confirm`.
- **Allowlist gate**: `rsvps` defaults to allowlist-only (only emails in `test-emails.txt` are submitted). Disabling requires interactive confirmation. `--send-emails --no-allowlist-only` is rejected unless `--future-only` is also set.
- **Past-event email auto-suppress**: every event in `rsvps` is checked against `start_at < now` before calling `add_guests`; past events are forced to `send_emails=False`. This guarantees no email blast can reach attendees of events that already happened, even if the CLI flags say otherwise.
- **Sanitize gate**: `load` refuses to publish events without a sanitized payload. Override with `--allow-unsanitized` only if intentional.
- **`reminders_disabled: true`** on every migrated event during initial load. Re-enable in the Luma UI per event after verification.
- **Slug uniqueness**: every slug carries the WP post ID as a suffix, preventing collisions with Luma's deleted-event slug grace period.
- **Tag-based review workflow**: every migrated event is tagged `migrated`. Event managers remove the tag once they've reviewed and approved each event in the UI. Filter the calendar by tag to see what's still pending.
- **Idempotency**: every stage is re-runnable. `extract`, `transform`, and `sanitize` skip already-done work unless `--force`. `load` skips already-migrated events.
