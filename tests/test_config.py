from pathlib import Path

import pytest
from pydantic import ValidationError

from migrate_calendar.config import Settings


def _write_env(tmp_path: Path, contents: str) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text(contents)
    return env_file


def test_loads_all_required_fields_from_env_file(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        """
WP_BASE_URL=https://training.example.com
WP_USERNAME=testuser
WP_APP_PASSWORD=aaaa bbbb cccc dddd
LUMA_API_KEY=secret_abc123
LUMA_CALENDAR_API_ID=cal-xyz
""",
    )

    settings = Settings(_env_file=env_file)

    assert str(settings.wp_base_url).rstrip("/") == "https://training.example.com"
    assert settings.wp_username == "testuser"
    assert settings.wp_app_password == "aaaa bbbb cccc dddd"
    assert settings.luma_api_key == "secret_abc123"
    assert settings.luma_calendar_api_id == "cal-xyz"


def test_defaults_applied_when_not_set(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        """
WP_BASE_URL=https://training.example.com
WP_USERNAME=testuser
WP_APP_PASSWORD=aaaa bbbb cccc dddd
LUMA_API_KEY=secret_abc123
LUMA_CALENDAR_API_ID=cal-xyz
""",
    )

    settings = Settings(_env_file=env_file)

    assert settings.default_timezone == "Australia/Brisbane"
    assert settings.rate_limit_per_second == 3


def test_missing_required_field_raises_validation_error(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        """
WP_BASE_URL=https://training.example.com
WP_USERNAME=testuser
""",
    )

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=env_file)

    error_str = str(exc_info.value)
    assert "LUMA_API_KEY" in error_str or "luma_api_key" in error_str


def test_invalid_timezone_string_still_accepted_as_string(tmp_path: Path) -> None:
    # We don't validate IANA tz at config time — failures surface at use time with a clear error.
    # This test pins the decision.
    env_file = _write_env(
        tmp_path,
        """
WP_BASE_URL=https://training.example.com
WP_USERNAME=testuser
WP_APP_PASSWORD=aaaa bbbb cccc dddd
LUMA_API_KEY=secret_abc123
LUMA_CALENDAR_API_ID=cal-xyz
DEFAULT_TIMEZONE=Not/AReal_Zone
""",
    )

    settings = Settings(_env_file=env_file)

    assert settings.default_timezone == "Not/AReal_Zone"
