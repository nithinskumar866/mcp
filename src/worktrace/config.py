"""Runtime configuration, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

_DEV_KEY = "worktrace-dev-only-insecure-key"


@dataclass(frozen=True)
class Settings:
    db_path: Path
    tenant_id: str
    # Any aggregate row backed by fewer than this many distinct human actors is suppressed.
    min_group_size: int
    # HMAC key used to pseudonymise source identities. Must be secret and stable per tenant.
    pseudonym_key: bytes

    @property
    def using_dev_key(self) -> bool:
        return self.pseudonym_key == _DEV_KEY.encode()


def load_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "db_path": Path(os.environ.get("WORKTRACE_DB", "data/worktrace.duckdb")),
        "tenant_id": os.environ.get("WORKTRACE_TENANT", "demo"),
        "min_group_size": int(os.environ.get("WORKTRACE_MIN_GROUP_SIZE", "3")),
        "pseudonym_key": os.environ.get("WORKTRACE_PSEUDONYM_KEY", _DEV_KEY).encode(),
    }
    values.update({k: v for k, v in overrides.items() if v is not None})
    values["db_path"] = Path(values["db_path"])  # type: ignore[arg-type]
    return Settings(**values)  # type: ignore[arg-type]
