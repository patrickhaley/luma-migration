from pathlib import Path

import pytest

from migrate_calendar.db import MappingDB


@pytest.fixture
def db(tmp_path: Path) -> MappingDB:
    return MappingDB(tmp_path / "migration.db")


def test_new_event_has_pending_status(db: MappingDB) -> None:
    db.upsert_event_pending(wp_post_id=101)
    row = db.get_event(101)
    assert row is not None
    assert row.wp_post_id == 101
    assert row.status == "pending"
    assert row.luma_event_api_id is None


def test_mark_event_migrated_stores_luma_ids(db: MappingDB) -> None:
    db.upsert_event_pending(wp_post_id=42)
    db.mark_event_migrated(
        wp_post_id=42,
        luma_event_api_id="evt-abc",
        luma_url="https://lu.ma/training-42",
    )
    row = db.get_event(42)
    assert row is not None
    assert row.status == "migrated"
    assert row.luma_event_api_id == "evt-abc"
    assert row.luma_url == "https://lu.ma/training-42"
    assert row.migrated_at is not None


def test_mark_event_failed_stores_error(db: MappingDB) -> None:
    db.upsert_event_pending(wp_post_id=99)
    db.mark_event_failed(wp_post_id=99, error="HTTP 500 from Luma")
    row = db.get_event(99)
    assert row is not None
    assert row.status == "failed"
    assert row.last_error == "HTTP 500 from Luma"


def test_is_migrated_true_only_when_status_migrated(db: MappingDB) -> None:
    db.upsert_event_pending(wp_post_id=1)
    assert db.is_migrated(1) is False

    db.mark_event_failed(wp_post_id=1, error="x")
    assert db.is_migrated(1) is False

    db.mark_event_migrated(
        wp_post_id=1,
        luma_event_api_id="evt-1",
        luma_url="https://lu.ma/1",
    )
    assert db.is_migrated(1) is True


def test_counts_by_status(db: MappingDB) -> None:
    for i in range(1, 6):
        db.upsert_event_pending(wp_post_id=i)
    db.mark_event_migrated(1, "evt-1", "https://lu.ma/1")
    db.mark_event_migrated(2, "evt-2", "https://lu.ma/2")
    db.mark_event_failed(3, error="boom")

    counts = db.event_counts()

    assert counts == {"pending": 2, "migrated": 2, "failed": 1}


def test_smoke_test_gate_defaults_to_not_passed(db: MappingDB) -> None:
    assert db.smoke_test_passed() is False


def test_recording_smoke_test_pass_flips_gate(db: MappingDB) -> None:
    db.record_smoke_test_passed()
    assert db.smoke_test_passed() is True


def test_rsvp_upsert_and_lookup(db: MappingDB) -> None:
    db.upsert_rsvp_pending(wp_post_id=10, email="alice@example.com", name="Alice")
    row = db.get_rsvp(wp_post_id=10, email="alice@example.com")
    assert row is not None
    assert row.status == "pending"
    assert row.name == "Alice"


def test_mark_rsvp_added_is_idempotent(db: MappingDB) -> None:
    db.upsert_rsvp_pending(wp_post_id=10, email="alice@example.com", name="Alice")
    db.mark_rsvp_added(wp_post_id=10, email="alice@example.com")
    db.mark_rsvp_added(wp_post_id=10, email="alice@example.com")
    row = db.get_rsvp(wp_post_id=10, email="alice@example.com")
    assert row is not None
    assert row.status == "added"


def test_migrated_event_url_is_retrievable_for_redirects(db: MappingDB) -> None:
    db.upsert_event_pending(wp_post_id=7)
    db.mark_event_migrated(7, "evt-7", "https://lu.ma/abc")
    urls = list(db.iter_migrated_urls())
    assert (7, "https://lu.ma/abc") in urls


def test_reopens_existing_database_file(tmp_path: Path) -> None:
    path = tmp_path / "migration.db"
    db1 = MappingDB(path)
    db1.upsert_event_pending(wp_post_id=501)
    db1.mark_event_migrated(501, "evt-501", "https://lu.ma/501")

    db2 = MappingDB(path)
    assert db2.is_migrated(501) is True


def test_pending_events_iterable_excludes_migrated(db: MappingDB) -> None:
    for i in (1, 2, 3):
        db.upsert_event_pending(wp_post_id=i)
    db.mark_event_migrated(2, "evt-2", "https://lu.ma/2")

    pending_ids = sorted(row.wp_post_id for row in db.iter_pending_events())

    assert pending_ids == [1, 3]


def test_reset_event_to_pending_for_pilot_reruns(db: MappingDB) -> None:
    db.upsert_event_pending(wp_post_id=77)
    db.mark_event_migrated(77, "evt-77", "https://lu.ma/77")
    assert db.is_migrated(77) is True

    db.reset_event_to_pending(77)

    row = db.get_event(77)
    assert row is not None
    assert row.status == "pending"
    assert row.luma_event_api_id is None
