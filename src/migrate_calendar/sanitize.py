"""AI-powered sanitization of event descriptions.

Redacts sensitive content (meeting URLs, emails, phone numbers, Drive links) and
lightly condenses prose. Google Drive links are flagged separately so a human can
optionally supply the file's contents to be woven into the public description.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Optional

DRIVE_URL_PATTERN = re.compile(
    r"https?://(?:drive|docs|sheets)\.google\.com/[^\s)>\"']+",
    re.IGNORECASE,
)

# The provenance footer is built deterministically by transform.py — we always know its
# shape. Split it out before sending to Claude so the model can't re-case or reformat it.
_PROVENANCE_FOOTER_START = re.compile(
    r"\n+---\s*\n+\*Imported from",
    re.IGNORECASE,
)


def _split_provenance_footer(description_md: str) -> tuple[str, str]:
    """Return (body, footer). Footer includes the leading `---` divider."""
    match = _PROVENANCE_FOOTER_START.search(description_md)
    if not match:
        return description_md, ""
    cut = match.start()
    body = description_md[:cut].rstrip()
    footer = description_md[cut:].lstrip("\n")
    return body, footer

_SYSTEM_PROMPT = """\
You are an editor rewriting WordPress event descriptions for a public Luma calendar. \
Apply good editorial judgment: produce a clean, succinct, professional description \
that reads well to an attendee who has never seen the original. You are not a \
transcriber — if the source is verbose, repetitive, or awkwardly phrased, rewrite \
it. Keep the meaning faithful, but the prose is yours.

# Length target

Aim short. Most descriptions should fit in **2–4 short paragraphs** (roughly 60–180 \
words of body text) plus an optional short bullet list if it improves scannability. \
Don't pad to reach a length; shorter is better when the source has little to say.

# What to redact (never appears in the output)

- Video-meeting URLs (Google Meet, Zoom, Microsoft Teams, Webex) — bare or in \
Markdown links. Also remove any preamble whose only purpose is to introduce the \
URL, e.g. "CLICK THIS LINK TO ACCESS GOOGLE MEET –".
- Email addresses and `mailto:` links.
- Phone numbers (Australian or international).
- "INSTRUCTIONS for Registering" / "INSTRUCTIONS for attending" blocks that walk \
the reader through the old WordPress flow — clicking "Going"/"RSVP", entering \
details, clicking "Add to Calendar", receiving a confirmation email with a ticket. \
These do not apply on Luma. Remove the whole block including its header.

# What to keep

- **Internal-policy notes** like "Please seek approval from your Franchise Owner \
before RSVPing to any training." Keep these — paraphrase only if it genuinely \
improves readability, otherwise leave them.
- **Content about the meeting itself** — agenda, who it's for, benefits, the \
presenter/instructor's sign-off and name.
# Google Drive / Docs / Sheets URLs — per-URL directives

Handled via the `drive_directives` block in the user message, if present:
- `drop`: remove the URL and surrounding Markdown scaffolding (e.g. \
`[text](drive-url)` disappears entirely — no dangling brackets).
- `paste`: replace the URL with the supplied `content`, woven into the description \
as natural prose. Summarize and integrate — don't dump the whole thing verbatim.
- `keep-link`: leave the URL in the description. If `content` is supplied, use it \
as a short one-line label for the link so attendees know what they're clicking.
- Any Drive URL not listed in `drive_directives`: treat as `drop`.

# Capitalization — get proper nouns right

Source descriptions often have inconsistent capitalization (sometimes lowercase \
where it should be uppercase, sometimes title-case on common nouns). Fix it. \
Apply standard English capitalization rules, with particular attention to:

- Brand and role names: **Acme Homes**, **Customer Success Manager**, \
**Regional Operations**, **Franchise Owner**.
- Acronyms: **RSVP**.
- Australian states / regions: **NSW**, **ACT**, **QLD**, **NT**, **SA**, \
**VIC**, **TAS**, **Australia**.
- Person names from the source (e.g. **Jordan Lee**, not "jordan lee").
- Section headings: use Title Case ("What You Will Cover", not "what You Will cover").

Do not fabricate proper nouns that aren't in the source.

# Structural rules

- **Never rewrite the event title.** The first heading in the description (typically \
`##` or `###` at the top, often bold) is the event name. Keep it byte-identical to \
the source except for fixing obvious capitalization (e.g. "sales induction" → "Sales \
Induction"). Do not paraphrase, re-order words, or replace with a generic label. If \
the source has no heading, do not fabricate one.
- Use real Markdown headings (`##`, `###`) when a section label appears. Don't \
leave "What You Will Cover" as a bare line of body text.
- Bullets are single lines: `- item`. No blank lines between bullets in the same list.
- Use only regular ASCII whitespace. Never emit zero-width spaces (U+200B), \
zero-width joiners, or BOMs. Replace non-breaking spaces with regular spaces.

# Output

Return strictly the JSON object described by the schema. No commentary, no Markdown \
fencing around the JSON.

In the `redactions` array, list each edit with a short label, e.g. \
`"Google Meet URL"`, `"email contact@example.com"`, \
`"INSTRUCTIONS for Registering block"`, `"Drive link pasted as prose"`, \
`"rewrote for brevity"`, `"fixed capitalization of proper nouns"`.\
"""

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "sanitized_description_md": {
            "type": "string",
            "description": "The rewritten description in Markdown.",
        },
        "redactions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Short labels describing each redaction performed.",
        },
    },
    "required": ["sanitized_description_md", "redactions"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class SanitizeResult:
    sanitized_description_md: str
    redactions: list[str]
    model: str


def detect_drive_urls(text: str) -> list[str]:
    """Return all unique Google Drive/Docs/Sheets URLs found in the text, in order."""
    seen: set[str] = set()
    out: list[str] = []
    for match in DRIVE_URL_PATTERN.finditer(text or ""):
        url = match.group(0).rstrip(".,;:")
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


# Patterns for the regex-based fallback sanitizer.
_MEET_URL_LINE_RE = re.compile(
    r"(?im)^.*(?:click\s+this\s+link\s+to\s+access.*)?(?:zoom\.us|meet\.google\.com|teams\.microsoft\.com|teams\.live\.com|webex\.com)[^\n]*\n?"
)
_EMAIL_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(mailto:[^)]+\)")
_EMAIL_PLAIN_RE = re.compile(r"[\w._%+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(
    r"(?:\+?61[\s-]?)?(?:\(0\d\)|0\d)[\s-]?\d{3,4}[\s-]?\d{3,4}"
)
_WP_INSTRUCTIONS_BLOCK_RE = re.compile(
    r"(?is)\n*INSTRUCTIONS\s+for\s+(?:Registering|attending)[^\n]*\n(?:\s*[-*]\s+[^\n]+\n?)+",
)
_MD_DRIVE_LINK_RE_TEMPLATE = r"\[[^\]]*\]\(%s[^)]*\)"


def _regex_sanitize_body(body: str, drive_directives: Optional[list[dict]]) -> str:
    """Deterministic minimal sanitizer used when the LLM is unreliable."""
    text = body
    text = _WP_INSTRUCTIONS_BLOCK_RE.sub("\n", text)
    text = _MEET_URL_LINE_RE.sub("", text)
    text = _EMAIL_MD_LINK_RE.sub("", text)
    text = _EMAIL_PLAIN_RE.sub("", text)
    text = _PHONE_RE.sub("", text)

    drive_keep_labels: dict[str, str] = {}
    drop_urls: list[str] = []
    paste_injections: list[tuple[str, str]] = []  # (url, content)
    for d in drive_directives or []:
        url = d["url"]
        decision = d["decision"]
        if decision == "keep-link":
            if d.get("content"):
                drive_keep_labels[url] = d["content"]
        elif decision == "paste":
            paste_injections.append((url, d.get("content") or ""))
            drop_urls.append(url)
        else:
            drop_urls.append(url)

    for url in drop_urls:
        md_link = re.compile(_MD_DRIVE_LINK_RE_TEMPLATE % re.escape(url))
        text = md_link.sub("", text)
        text = text.replace(url, "")
    # Append any paste content at the end (can't reliably splice at the original position).
    for url, content in paste_injections:
        if content:
            text += f"\n\n{content.strip()}"

    # Tidy: strip dangling lead-ins left behind after removing an email/URL
    # ("You can email us at:", "Contact us at —", etc.).
    text = re.sub(
        r"(?im)^[^\n]*?(?:email|contact|reach|call|phone)\s*(?:us|me|them)?\s*"
        r"(?:at|on)[\s\.:–—-]*$",
        "",
        text,
    )
    # Collapse runs of empty lines / trailing whitespace.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'-]{3,}")
_STOPWORDS = {
    "this", "that", "with", "from", "have", "will", "your", "their", "they",
    "please", "here", "there", "about", "which", "while", "where", "when",
    "then", "also", "some", "like", "more", "than", "into", "them", "been",
    "were", "what", "want", "just", "only", "over", "most", "much", "much",
    "next", "join", "come", "make", "made", "before", "after", "during",
    "through", "these", "those", "other", "would", "could", "should", "must",
    "each", "many", "such", "every",
}


def _significant_tokens(text: str) -> set[str]:
    """Return lowercased non-stopword tokens of length >= 4."""
    return {w.lower() for w in _WORD_RE.findall(text) if w.lower() not in _STOPWORDS}


def _fidelity_score(source_body: str, output_body: str) -> float:
    """Fraction of source's significant tokens that also appear in the output.

    1.0 = every meaningful source word made it through. Below ~0.5 means Claude
    is paraphrasing aggressively or hallucinating a different topic entirely.
    Returns 1.0 for trivially short sources (not enough signal to judge).
    """
    src = _significant_tokens(source_body)
    if len(src) < 10:
        return 1.0
    out = _significant_tokens(output_body)
    return len(src & out) / len(src)


def _looks_degenerate(text: str) -> bool:
    """Detect output that's collapsed into a repetition loop (Claude failure mode).

    Flags if any 25-char window appears 8+ times in the body — loose enough to
    tolerate a natural brand-name repetition ("Acme Homes …") but catches the
    "same phrase 30+ times" loop Claude occasionally produces.
    """
    if len(text) < 100:
        return False
    window = 25
    counts: dict[str, int] = {}
    for i in range(len(text) - window):
        slice_ = text[i : i + window]
        counts[slice_] = counts.get(slice_, 0) + 1
        if counts[slice_] >= 8:
            return True
    return False


def sanitize_description(
    description_md: str,
    *,
    client,
    model: str,
    drive_directives: Optional[list[dict]] = None,
    _max_attempts: int = 2,
) -> SanitizeResult:
    """Call Claude to sanitize (and optionally enrich) a single description.

    `client` is an `anthropic.Anthropic` instance. Passed in so callers can reuse
    a single client across the whole batch and so tests can inject a fake.

    `drive_directives` is an optional list of per-URL instructions:
        [{"url": "...", "decision": "drop"|"paste"|"keep-link", "content": "..."}]
    `content` is ignored for `drop`, required for `paste`, optional for `keep-link`.

    Automatically retries once if the first response looks degenerate (repetition loop).
    """
    body, footer = _split_provenance_footer(description_md)
    user_parts: list[str] = [
        "Here is the original event description in Markdown:",
        "",
        "<description>",
        body,
        "</description>",
    ]
    if drive_directives:
        user_parts += ["", "<drive_directives>"]
        for d in drive_directives:
            user_parts.append(f"- url: {d['url']}")
            user_parts.append(f"  decision: {d['decision']}")
            content = d.get("content")
            if content:
                user_parts.append("  content: |")
                for line in content.splitlines() or [""]:
                    user_parts.append(f"    {line}")
        user_parts.append("</drive_directives>")
    user_content = "\n".join(user_parts)

    last_error: Optional[Exception] = None
    raw_body: Optional[str] = None
    redactions: list[str] = []

    for attempt in range(1, _max_attempts + 1):
        response = client.messages.create(
            model=model,
            max_tokens=4096,
            system=[
                {
                    "type": "text",
                    "text": _SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_content}],
            output_config={
                "format": {"type": "json_schema", "schema": _OUTPUT_SCHEMA},
            },
        )
        text_blocks = [b.text for b in response.content if getattr(b, "type", None) == "text"]
        if not text_blocks:
            last_error = RuntimeError(
                f"Claude returned no text block. Blocks: "
                f"{[getattr(b, 'type', '?') for b in response.content]}"
            )
            continue
        text = "".join(text_blocks)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            preview = text[:400].replace("\n", "\\n")
            last_error = RuntimeError(
                f"Claude's response was not valid JSON ({e}). "
                f"stop_reason={getattr(response, 'stop_reason', '?')}, "
                f"len={len(text)}, preview={preview!r}"
            )
            continue

        candidate = data["sanitized_description_md"]
        if _looks_degenerate(candidate):
            last_error = RuntimeError(
                f"Claude output looks degenerate (repetition loop), attempt {attempt}"
            )
            continue

        # Compare against the regex-stripped baseline, NOT the raw source. Claude
        # is asked to remove sensitive content + the WP instruction block + maybe
        # condense prose, so a comparison against the raw source unfairly penalises
        # a faithful redaction. The regex baseline captures what we actually expect
        # to survive — fabrication still scores low against it.
        baseline = _regex_sanitize_body(body, drive_directives or [])
        score = _fidelity_score(baseline, candidate)
        if score < 0.5:
            last_error = RuntimeError(
                f"Claude output has low fidelity to source "
                f"(token overlap {score:.0%}, attempt {attempt}). "
                f"Model may be hallucinating — try `--model claude-opus-4-7` for this event."
            )
            continue

        raw_body = candidate
        redactions = list(data.get("redactions") or [])
        break

    if raw_body is None:
        # Every LLM attempt failed (degenerate loop, bad JSON, or low fidelity).
        # Fall back to a deterministic regex strip so we still produce a safe,
        # faithful sanitized payload. Output won't be prose-polished but it
        # guarantees the redaction categories are enforced.
        raw_body = _regex_sanitize_body(body, drive_directives)
        redactions = [f"regex fallback ({last_error})"]

    cleaned_body = _clean_whitespace(raw_body)
    cleaned_body = _enforce_proper_nouns(cleaned_body)
    if footer:
        cleaned_body = f"{cleaned_body}\n\n{footer.rstrip()}"
    return SanitizeResult(
        sanitized_description_md=cleaned_body,
        redactions=redactions,
        model=model,
    )


_EXOTIC_WHITESPACE = {
    "​": "",       # zero-width space
    "‌": "",       # zero-width non-joiner
    "‍": "",       # zero-width joiner
    "﻿": "",       # BOM / zero-width no-break space
    " ": " ",      # non-breaking space → regular space
    " ": " ",      # narrow no-break space → regular space
}

_BULLET_GAP_RE = re.compile(r"(^|\n)(\s*[-*+] [^\n]+)\n\s*\n(?=\s*[-*+] )")

# Canonical forms for proper nouns the model tends to miscapitalize. Extend freely —
# longest phrases are applied first so "Sales Consultants" wins over "Sales". Matched
# case-insensitively; word-boundaries that tolerate periods and hyphens. This is an
# illustrative starter list — customize it with your own organization's brand,
# program, and role names before running sanitize for real.
PROPER_NOUN_CANON: list[str] = [
    # Brand + programs
    "Acme Homes",
    "Acme Way",
    "Sales Induction",
    # Roles
    "Franchise Owners",
    "Franchise Owner",
    "Sales Manager",
    "Construction Supervisor",
    # Section headings that recur
    "What You Will Cover",
    "How to Attend",
    "Who Should Attend",
    # Regions / countries
    "Australia",
    "Australian",
    # Acronyms (case-normalise so "rsvp" / "Rsvp" become "RSVP")
    "RSVP",
    "RSVPing",
    "NSW",
    "ACT",
    "QLD",
    "NT",
    "SA",
    "VIC",
    "TAS",
    "WA",
]


def _enforce_proper_nouns(text: str) -> str:
    """Force canonical casing on well-known proper nouns.

    Longest entries applied first so compound terms win over sub-terms. The
    `(?<!\\w)` / `(?!\\w)` boundaries tolerate periods inside abbreviations
    (e.g. `U.S.`) that standard `\\b` can't handle cleanly.
    """
    for canonical in sorted(PROPER_NOUN_CANON, key=len, reverse=True):
        pattern = re.compile(
            r"(?<!\w)" + re.escape(canonical) + r"(?!\w)",
            re.IGNORECASE,
        )
        text = pattern.sub(canonical, text)
    return text


def _clean_whitespace(text: str) -> str:
    """Deterministic cleanup the model can't be trusted to do perfectly."""
    for char, replacement in _EXOTIC_WHITESPACE.items():
        text = text.replace(char, replacement)
    # Collapse blank lines between consecutive bullets (markdownify artifact the model often mirrors).
    while True:
        new = _BULLET_GAP_RE.sub(r"\1\2\n", text)
        if new == text:
            break
        text = new
    return text.strip()
