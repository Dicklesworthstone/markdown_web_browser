"""Token-bucket rate limit shared by every API worker."""

from __future__ import annotations

import math
import time

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlmodel import Field, SQLModel


class RateLimitBucket(SQLModel, table=True):
    """Shared token state; independent API workers consume the same bucket."""

    key: str = Field(primary_key=True)
    tokens: float
    updated_at: float


def consume_shared(engine: Engine, key: str, limit: int) -> tuple[bool, dict[str, int]]:
    if limit <= 0:
        raise ValueError("Rate limit must be positive")
    with engine.begin() as conn:
        # Serialize read/refill/consume across connections and processes.
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        now = time.time()
        row = conn.execute(
            text("SELECT tokens, updated_at FROM ratelimitbucket WHERE key = :key"),
            {"key": key},
        ).first()
        tokens = (
            float(limit)
            if row is None
            else min(
                float(limit),
                row[0] + max(0, now - row[1]) * limit / 60.0,
            )
        )
        allowed = tokens >= 1
        if allowed:
            tokens -= 1
        conn.execute(
            text(
                "INSERT INTO ratelimitbucket (key, tokens, updated_at) "
                "VALUES (:key, :tokens, :now) ON CONFLICT(key) DO UPDATE SET "
                "tokens = excluded.tokens, updated_at = excluded.updated_at"
            ),
            {"key": key, "tokens": tokens, "now": now},
        )
        return allowed, {
            "limit": limit,
            "remaining": int(tokens),
            "reset": math.ceil(now + (limit - tokens) * 60.0 / limit),
            "retry_after": max(1, math.ceil((1 - tokens) * 60.0 / limit)),
        }
