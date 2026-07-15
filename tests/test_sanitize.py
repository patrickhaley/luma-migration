import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from migrate_calendar.sanitize import (
    detect_drive_urls,
    sanitize_description,
)

TEST_MODEL = "claude-test-model"


def _sanitize(description_md: str, *, client, **kwargs):
    kwargs.setdefault("model", TEST_MODEL)
    return sanitize_description(description_md, client=client, **kwargs)


@dataclass
class FakeTextBlock:
    text: str
    type: str = "text"


class FakeClient:
    """Stand-in for anthropic.Anthropic that records the last call and replies with a canned JSON body."""

    def __init__(self, response_json: str) -> None:
        self._response_json = response_json
        self.messages = MagicMock()
        self.messages.create = MagicMock(
            return_value=MagicMock(content=[FakeTextBlock(text=response_json)])
        )

    def last_kwargs(self) -> dict[str, Any]:
        return self.messages.create.call_args.kwargs


# ---- detect_drive_urls ----


@pytest.mark.parametrize(
    "text, expected",
    [
        ("see https://drive.google.com/file/d/abc/view", ["https://drive.google.com/file/d/abc/view"]),
        ("notes at https://docs.google.com/document/d/xyz/edit?usp=sharing", ["https://docs.google.com/document/d/xyz/edit?usp=sharing"]),
        ("roster https://sheets.google.com/spreadsheets/d/q/edit", ["https://sheets.google.com/spreadsheets/d/q/edit"]),
        ("no drive links here", []),
        (
            "first https://drive.google.com/file/d/a and again https://drive.google.com/file/d/a plus https://docs.google.com/d/b",
            ["https://drive.google.com/file/d/a", "https://docs.google.com/d/b"],
        ),
    ],
)
def test_detect_drive_urls(text: str, expected: list[str]) -> None:
    assert detect_drive_urls(text) == expected


def test_detect_drive_urls_strips_trailing_punctuation() -> None:
    assert detect_drive_urls("see (https://drive.google.com/file/d/a).") == [
        "https://drive.google.com/file/d/a"
    ]


# ---- sanitize_description ----


def test_sanitize_returns_parsed_result() -> None:
    client = FakeClient(
        '{"sanitized_description_md": "clean description", "redactions": ["Google Meet URL", "email"]}'
    )

    result = _sanitize("original with meet.google.com/abc", client=client)

    assert result.sanitized_description_md == "clean description"
    assert result.redactions == ["Google Meet URL", "email"]
    assert result.model == TEST_MODEL


def test_sanitize_uses_prompt_caching_on_system() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    _sanitize("anything", client=client)

    kwargs = client.last_kwargs()
    assert kwargs["model"] == TEST_MODEL
    assert isinstance(kwargs["system"], list) and len(kwargs["system"]) == 1
    system_block = kwargs["system"][0]
    assert system_block["cache_control"] == {"type": "ephemeral"}
    # The system prompt should mention the redaction categories
    assert "Google Meet" in system_block["text"]
    assert "Drive" in system_block["text"]


def test_sanitize_requests_json_schema_output() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    _sanitize("anything", client=client)

    kwargs = client.last_kwargs()
    fmt = kwargs["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    schema = fmt["schema"]
    assert set(schema["required"]) == {"sanitized_description_md", "redactions"}


def test_sanitize_serializes_paste_directive() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    _sanitize(
        "Pre-read: https://drive.google.com/file/d/abc",
        client=client,
        drive_directives=[{
            "url": "https://drive.google.com/file/d/abc",
            "decision": "paste",
            "content": "Agenda: intros, Q&A, next steps.",
        }],
    )

    user_msg = client.last_kwargs()["messages"][0]["content"]
    assert "<drive_directives>" in user_msg
    assert "decision: paste" in user_msg
    assert "Agenda: intros, Q&A, next steps." in user_msg


def test_sanitize_serializes_keep_link_with_content() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    _sanitize(
        "Workbook: https://drive.google.com/file/d/xyz",
        client=client,
        drive_directives=[{
            "url": "https://drive.google.com/file/d/xyz",
            "decision": "keep-link",
            "content": "Attendee workbook — sign in with your Acme Homes account.",
        }],
    )

    user_msg = client.last_kwargs()["messages"][0]["content"]
    assert "decision: keep-link" in user_msg
    assert "sign in with your Acme Homes account" in user_msg


def test_sanitize_serializes_drop_without_content() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    _sanitize(
        "x",
        client=client,
        drive_directives=[{
            "url": "https://drive.google.com/file/d/z",
            "decision": "drop",
        }],
    )

    user_msg = client.last_kwargs()["messages"][0]["content"]
    assert "decision: drop" in user_msg
    assert "content:" not in user_msg


def test_sanitize_omits_directives_block_when_absent() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    _sanitize("just some text", client=client)

    user_msg = client.last_kwargs()["messages"][0]["content"]
    assert "<drive_directives>" not in user_msg


def test_sanitize_strips_zero_width_spaces_from_claude_output() -> None:
    # Claude sometimes emits U+200B strays; our post-process must clean them.
    dirty = (
        '{"sanitized_description_md": "## ​Hello\\n\\n​Some text\\n- ​item",'
        ' "redactions": []}'
    )
    client = FakeClient(dirty)

    result = _sanitize("x", client=client)

    assert "​" not in result.sanitized_description_md


def test_sanitize_collapses_blank_lines_between_bullets() -> None:
    dirty = (
        '{"sanitized_description_md": "- one\\n    \\n- two\\n    \\n- three",'
        ' "redactions": []}'
    )
    client = FakeClient(dirty)

    result = _sanitize("x", client=client)

    assert result.sanitized_description_md == "- one\n- two\n- three"


def test_sanitize_preserves_footer_verbatim_without_sending_to_claude() -> None:
    # Footer is deterministic; Claude shouldn't see it. The returned sanitized text
    # must contain the footer byte-for-byte regardless of what the model replied.
    client = FakeClient('{"sanitized_description_md": "Rewritten body.", "redactions": []}')

    source = (
        "## Sales Induction\n\n"
        "Welcome to the session. Click https://meet.google.com/abc to join.\n\n"
        "---\n\n"
        "*Imported from training.example.com.*\n"
        "- Original: <https://training.example.com/event/x/>\n"
        "- Organizer: Franchise Operations\n"
        "- Instructor: Jordan Lee\n"
    )

    result = _sanitize(source, client=client)

    # Claude only saw the body, not the footer.
    user_msg = client.last_kwargs()["messages"][0]["content"]
    assert "Imported from" not in user_msg
    assert "Jordan Lee" not in user_msg

    # The returned text carries the footer verbatim.
    assert "*Imported from training.example.com.*" in result.sanitized_description_md
    assert "- Organizer: Franchise Operations" in result.sanitized_description_md
    assert "- Instructor: Jordan Lee" in result.sanitized_description_md


def test_sanitize_enforces_canonical_proper_nouns() -> None:
    body_with_bad_casing = (
        "Welcome to acme homes — our sales manager runs the Sales induction. "
        "Please see your franchise owner before RSVPing. "
        "We're based in australia. "
        "States: nsw, act, qld."
    )
    payload = json.dumps(
        {"sanitized_description_md": body_with_bad_casing, "redactions": []}
    )
    client = FakeClient(payload)

    result = _sanitize("source", client=client)
    out = result.sanitized_description_md

    assert "Acme Homes" in out
    assert "Sales Manager" in out
    assert "Sales Induction" in out
    assert "Franchise Owner" in out
    assert "RSVPing" in out
    assert "Australia" in out
    assert "NSW" in out and "ACT" in out and "QLD" in out


def test_proper_noun_fixup_is_word_bounded() -> None:
    # "sa" appears inside "sample" but must not become "SA"
    payload = json.dumps(
        {"sanitized_description_md": "This is a sample sentence.", "redactions": []}
    )
    client = FakeClient(payload)

    result = _sanitize("x", client=client)

    assert "sample" in result.sanitized_description_md
    assert "SAmple" not in result.sanitized_description_md


def test_sanitize_retries_on_degenerate_output_and_succeeds() -> None:
    good_payload = json.dumps(
        {"sanitized_description_md": "Clean well-written description.", "redactions": []}
    )
    degenerate_payload = json.dumps(
        {
            "sanitized_description_md": (
                "**Acme Homes** " * 30 + "**Acme Homes** **Acme Homes** **Acme Homes**"
            ),
            "redactions": [],
        }
    )
    client = FakeClient(good_payload)
    # Rig the mock to return degenerate the first call, good the second.
    client.messages.create.side_effect = [
        MagicMock(content=[FakeTextBlock(text=degenerate_payload)]),
        MagicMock(content=[FakeTextBlock(text=good_payload)]),
    ]

    result = _sanitize("x", client=client)

    assert "Clean well-written description." in result.sanitized_description_md
    assert client.messages.create.call_count == 2


def test_sanitize_falls_back_to_regex_on_low_fidelity() -> None:
    source = (
        "Franchise Owners Monthly Coaching Session. "
        "Join us for the National Franchise Owners session where Franchise Owners "
        "gather to discuss business topics. "
        "Contact us at trainingandevents@example.com. "
        "Jordan Lee, National Leadership."
    )
    hallucinated = json.dumps(
        {
            "sanitized_description_md": (
                "Alien spaceship landing procedure discussion. "
                "Cosmic rays intergalactic zebra harmonica ballet."
            ),
            "redactions": [],
        }
    )
    client = FakeClient(hallucinated)

    result = _sanitize(source, client=client)

    # Hallucinated content did NOT win — regex fallback kicked in.
    assert "Alien spaceship" not in result.sanitized_description_md
    # Real source content survived.
    assert "Franchise Owners" in result.sanitized_description_md
    assert "Jordan Lee" in result.sanitized_description_md
    # Email got stripped by regex.
    assert "trainingandevents@example.com" not in result.sanitized_description_md
    # Redaction label reflects the fallback.
    assert any("regex fallback" in r for r in result.redactions)


def test_sanitize_falls_back_when_all_retries_degenerate() -> None:
    source = (
        "Franchise Owners Monthly Coaching Session. Join us for the National "
        "Franchise Owners session where franchise owners gather to discuss business "
        "topics. Contact trainingandevents@example.com. Jordan Lee."
    )
    degenerate_payload = json.dumps(
        {
            "sanitized_description_md": (
                "**Acme Homes** " * 30 + "**Acme Homes** **Acme Homes** **Acme Homes**"
            ),
            "redactions": [],
        }
    )
    client = FakeClient(degenerate_payload)

    result = _sanitize(source, client=client)

    # Source content survives; email gets stripped; redaction label says fallback.
    assert "Franchise Owners" in result.sanitized_description_md
    assert "trainingandevents@example.com" not in result.sanitized_description_md
    assert any("regex fallback" in r for r in result.redactions)


def test_sanitize_respects_explicit_model_override() -> None:
    client = FakeClient('{"sanitized_description_md": "x", "redactions": []}')

    result = _sanitize("x", client=client, model="claude-override-model")

    assert client.last_kwargs()["model"] == "claude-override-model"
    assert result.model == "claude-override-model"
