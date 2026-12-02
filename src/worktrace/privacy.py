"""Privacy guardrails: pseudonymisation and small-group suppression.

WorkTrace analyses processes, not people. These helpers are what enforce that
in code rather than in policy:

* identities are replaced by keyed hashes before they are stored;
* no tool offers a per-actor grouping;
* any aggregate backed by fewer than `min_group_size` distinct humans is dropped.
"""

from __future__ import annotations

import hashlib
import re
import hmac
from collections.abc import Iterable


def pseudonymize(key: bytes, source: str, identity: str) -> str:
    digest = hmac.new(key, f"{source}:{identity}".encode(), hashlib.sha256).hexdigest()
    return f"a_{digest[:16]}"


def suppress_small_groups(
    rows: Iterable[dict], min_group_size: int, count_field: str = "_human_actors"
) -> tuple[list[dict], int]:
    """Drop rows whose human-actor count is between 1 and min_group_size - 1.

    Rows with zero human actors (purely bot activity) are kept: they describe
    automation, not people. The count field is removed from returned rows.
    """
    kept: list[dict] = []
    suppressed = 0
    for row in rows:
        humans = row.pop(count_field, None)
        if humans is not None and 0 < humans < min_group_size:
            suppressed += 1
            continue
        kept.append(row)
    return kept, suppressed


# Free text written by users (decision titles, rationale) is stored, so it is scrubbed first.
# Patterns are deliberately broad: a false positive costs a word, a miss leaks a secret.
_SCRUB_PATTERNS: list[tuple[str, str]] = [
    ("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    ("url_query", r"(?<=\S\?)[^\s#\[\]]*=[^\s#\[\]]*"),
    ("jwt", r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ("github_token", r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    ("slack_token", r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    ("aws_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("api_key", r"\b(?:sk|pk|rk)[-_](?:live|test|proj)?[-_]?[A-Za-z0-9]{16,}"),
    ("bearer", r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    ("credential", r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S+"),
    ("email", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    ("long_secret", r"\b[A-Za-z0-9+/_-]{32,}={0,2}"),
]
_SCRUB_RES = [(name, re.compile(rx)) for name, rx in _SCRUB_PATTERNS]


def scrub_text(text: str) -> tuple[str, list[str]]:
    """Redact secrets and contact details from free text. Returns (clean text, kinds redacted)."""
    found: list[str] = []
    for name, rx in _SCRUB_RES:
        text, n = rx.subn(f"[redacted {name.replace('_', ' ')}]", text)
        found.extend([name] * n)
    return text, found
