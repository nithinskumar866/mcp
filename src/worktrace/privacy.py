"""Privacy guardrails: pseudonymisation and small-group suppression.

WorkTrace analyses processes, not people. These helpers are what enforce that
in code rather than in policy:

* identities are replaced by keyed hashes before they are stored;
* no tool offers a per-actor grouping;
* any aggregate backed by fewer than `min_group_size` distinct humans is dropped.
"""

from __future__ import annotations

import hashlib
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
