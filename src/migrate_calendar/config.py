from pydantic import Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    wp_base_url: HttpUrl
    wp_username: str
    wp_app_password: str

    luma_api_key: str
    luma_calendar_api_id: str

    anthropic_api_key: str | None = None
    sanitize_model: str = Field(default="claude-sonnet-4-6")

    # Luma `tint_color` hex applied to every migrated event. Blank string = don't send
    # (event will inherit the calendar's default tint). Neutral gray by default to
    # override the calendar's "cranberry" default.
    luma_tint_color: str = Field(default="#6B7280")

    # Name of the Luma event tag applied to every migrated event via the
    # /v1/calendar/event-tags/apply endpoint. Blank = don't apply any tag.
    luma_event_tag: str = Field(default="migrated")

    # Comma-separated emails of additional hosts to add to every event (alongside
    # any instructor hosts derived from the WP custom_fields). Blank by default —
    # set explicitly in .env if you want every event co-hosted by specific people.
    luma_additional_hosts: str = Field(default="")

    default_timezone: str = Field(default="Australia/Brisbane")
    rate_limit_per_second: int = Field(default=3, ge=1, le=50)
