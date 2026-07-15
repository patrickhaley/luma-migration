"""Minimal CLI smoke tests — focused on safety gates, not orchestration coverage."""

import json
from pathlib import Path

from typer.testing import CliRunner

from migrate_calendar import cli
from migrate_calendar.db import MappingDB


runner = CliRunner()


def _write_env(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "WP_BASE_URL=https://training.example.com\n"
        "WP_USERNAME=u\n"
        "WP_APP_PASSWORD=pw\n"
        "LUMA_API_KEY=secret_test\n"
        "LUMA_CALENDAR_API_ID=cal-test\n"
    )


def test_status_runs_with_fresh_db(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)

    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 0, result.output
    assert "Migration status" in result.output
    assert "Smoke test passed: " in result.output


def test_transform_fails_without_extract(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)

    result = runner.invoke(cli.app, ["transform"])

    assert result.exit_code == 1
    assert "extract" in result.output


def test_load_dry_run_writes_payloads_without_luma(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)

    payload_dir = tmp_path / "export" / "payloads"
    payload_dir.mkdir(parents=True)
    (payload_dir / "101.json").write_text(
        json.dumps({"name": "X", "start_at": "2026-01-01T00:00:00Z", "timezone": "UTC"})
    )

    db = MappingDB(tmp_path / "migration.db")
    db.upsert_event_pending(101)
    db.close()

    result = runner.invoke(cli.app, ["load", "--dry-run", "--allow-unsanitized"])

    assert result.exit_code == 0, result.output
    dry_run_file = tmp_path / "export" / "dry-run-payloads.jsonl"
    assert dry_run_file.exists()
    line = dry_run_file.read_text().strip()
    assert '"wp_id": 101' in line


def test_rsvps_refuses_without_smoke_test(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    # Make allowlist non-empty so we test the smoke-test gate, not the allowlist gate.
    (tmp_path / "test-emails.txt").write_text("patrick@example.com\n")

    result = runner.invoke(cli.app, ["rsvps", "--dry-run"])

    assert result.exit_code == 1
    assert "Smoke test not passed" in result.output


def test_rsvps_refuses_with_empty_allowlist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    db = MappingDB(tmp_path / "migration.db")
    db.record_smoke_test_passed()
    db.close()

    result = runner.invoke(cli.app, ["rsvps", "--dry-run"])

    assert result.exit_code == 1
    assert "allowlist" in result.output.lower()


def test_smoke_test_confirm_records_pass(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(cli.app, ["smoke-test-confirm"])

    assert result.exit_code == 0
    db = MappingDB(tmp_path / "migration.db")
    assert db.smoke_test_passed() is True
    db.close()


def _seed_two_events_for_rsvps(tmp_path: Path) -> None:
    """Past event 100 (2020) and future event 200 (2099), each with one RSVP cached."""
    payload_dir = tmp_path / "export" / "payloads"
    rsvps_dir = tmp_path / "export" / "rsvps"
    payload_dir.mkdir(parents=True)
    rsvps_dir.mkdir(parents=True)

    (payload_dir / "100.json").write_text(
        json.dumps({"name": "past", "start_at": "2020-01-01T00:00:00Z", "timezone": "UTC"})
    )
    (payload_dir / "200.json").write_text(
        json.dumps({"name": "future", "start_at": "2099-01-01T00:00:00Z", "timezone": "UTC"})
    )
    (rsvps_dir / "100.json").write_text(json.dumps([{"email": "patrick@example.com", "name": "P"}]))
    (rsvps_dir / "200.json").write_text(json.dumps([{"email": "patrick@example.com", "name": "P"}]))

    db = MappingDB(tmp_path / "migration.db")
    db.record_smoke_test_passed()
    db.mark_event_migrated(100, "evt-past", "https://lu.ma/past")
    db.mark_event_migrated(200, "evt-future", "https://lu.ma/future")
    db.close()

    (tmp_path / "test-emails.txt").write_text("patrick@example.com\n")


def test_rsvps_past_only_silences_emails_for_past_events(tmp_path: Path, monkeypatch) -> None:
    """`--past-only --send-emails` must NOT actually send emails (past auto-suppress)."""
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _seed_two_events_for_rsvps(tmp_path)

    calls: list[dict] = []

    class FakeLuma:
        def __init__(self, *_, **__): pass
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def add_guests(self, *, event_api_id, guests, send_emails=False, confirm_safety=False):
            calls.append({"event_api_id": event_api_id, "send_emails": send_emails, "confirm_safety": confirm_safety})
            return {"ok": True}

    monkeypatch.setattr(cli, "LumaClient", FakeLuma)

    result = runner.invoke(cli.app, ["rsvps", "--past-only", "--send-emails"])

    assert result.exit_code == 0, result.output
    # Only the past event got a call, and emails were forced off.
    assert len(calls) == 1
    assert calls[0]["event_api_id"] == "evt-past"
    assert calls[0]["send_emails"] is False
    assert calls[0]["confirm_safety"] is False


def test_rsvps_future_only_send_emails_only_targets_future(tmp_path: Path, monkeypatch) -> None:
    """`--future-only --send-emails` mails future-event guests but never past ones."""
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _seed_two_events_for_rsvps(tmp_path)

    calls: list[dict] = []

    class FakeLuma:
        def __init__(self, *_, **__): pass
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def add_guests(self, *, event_api_id, guests, send_emails=False, confirm_safety=False):
            calls.append({"event_api_id": event_api_id, "send_emails": send_emails, "confirm_safety": confirm_safety})
            return {"ok": True}

    monkeypatch.setattr(cli, "LumaClient", FakeLuma)

    # Allowlist mode keeps the existing safety prompt path simple.
    result = runner.invoke(cli.app, ["rsvps", "--future-only", "--send-emails"], input="y\n")

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["event_api_id"] == "evt-future"
    assert calls[0]["send_emails"] is True
    assert calls[0]["confirm_safety"] is True


def test_future_attendees_csv_excludes_past_events(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)

    payload_dir = tmp_path / "export" / "payloads"
    rsvps_dir = tmp_path / "export" / "rsvps"
    payload_dir.mkdir(parents=True)
    rsvps_dir.mkdir(parents=True)

    (payload_dir / "100.json").write_text(
        json.dumps({"name": "past", "start_at": "2020-01-01T00:00:00Z", "timezone": "UTC"})
    )
    (payload_dir / "200.json").write_text(
        json.dumps({"name": "future-1", "start_at": "2099-01-15T03:00:00Z", "timezone": "UTC"})
    )
    (payload_dir / "300.json").write_text(
        json.dumps({"name": "future-2", "start_at": "2099-01-10T03:00:00Z", "timezone": "UTC"})
    )
    (rsvps_dir / "100.json").write_text(json.dumps([{"email": "should-not-appear@x.com", "name": "X"}]))
    (rsvps_dir / "200.json").write_text(json.dumps([
        {"email": "Alice@Example.com", "name": "Alice"},
        {"email": "bob@example.com", "name": "Bob"},
    ]))
    (rsvps_dir / "300.json").write_text(json.dumps([{"email": "carol@example.com", "name": "Carol"}]))

    (tmp_path / "export" / "events.json").write_text(json.dumps([
        {"id": 100, "title": "past-title", "url": "https://wp.example/past"},
        {"id": 200, "title": "future-1-title", "url": "https://wp.example/future-1"},
        {"id": 300, "title": "future-2-title", "url": "https://wp.example/future-2"},
    ]))

    db = MappingDB(tmp_path / "migration.db")
    db.mark_event_migrated(100, "evt-past", "https://lu.ma/past")
    db.mark_event_migrated(200, "evt-future-1", "https://lu.ma/future-1")
    db.mark_event_migrated(300, "evt-future-2", "https://lu.ma/future-2")
    db.close()

    result = runner.invoke(cli.app, ["future-attendees", "--output", "out.csv"])

    assert result.exit_code == 0, result.output
    csv_text = (tmp_path / "out.csv").read_text()
    lines = csv_text.strip().splitlines()
    assert lines[0] == "email,name,wp_event_id,event_title,event_start_local,wp_url,luma_url"
    # 3 future-event rows, no past row.
    assert len(lines) == 4
    assert "should-not-appear" not in csv_text
    # Email lowercased + stripped.
    assert "alice@example.com" in csv_text
    assert "Alice@Example.com" not in csv_text
    # Chronological: future-2 (Jan 10) before future-1 (Jan 15).
    assert lines[1].startswith("carol@example.com")
    assert lines[2].startswith("alice@example.com") or lines[3].startswith("alice@example.com")
    # Brisbane offset (+10:00) on the start_local column.
    assert "+10:00" in lines[1]


def test_rsvps_rejects_two_scope_flags(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_env(tmp_path)
    _seed_two_events_for_rsvps(tmp_path)

    result = runner.invoke(cli.app, ["rsvps", "--past-only", "--future-only", "--dry-run"])

    assert result.exit_code == 2
    assert "at most one" in result.output.lower()
