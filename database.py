"""SQLite storage (aiosqlite) for users, tier quotas and payments.

Tables
------
users
    user_id        INTEGER PRIMARY KEY   (Telegram user id)
    username       TEXT
    tier           TEXT  ('free' / 'pro')
    tier_until  INTEGER (unix timestamp, NULL = no paid tier)
    videos_today   INTEGER (videos downloaded today, UTC day)
    photos_today   INTEGER (photos downloaded today, UTC day)
    last_reset     TEXT (YYYY-MM-DD, UTC — the day the counters count for)

payments
    id             INTEGER PRIMARY KEY AUTOINCREMENT
    user_id        INTEGER
    plan           TEXT  (package key: "7" / "30" / "90")
    tier           TEXT  (tier the payment activated, e.g. "pro")
    amount_stars   INTEGER
    payment_date   INTEGER (unix timestamp)
    tier_until  INTEGER (unix timestamp — tier expiry after this payment)

Quotas are per kind: a video (or MP3 from a video) spends the video quota,
a photo spends the photo quota.
"""

import os
import time
from datetime import datetime, timezone

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    tier TEXT NOT NULL DEFAULT 'free',
    tier_until INTEGER,
    videos_today INTEGER NOT NULL DEFAULT 0,
    photos_today INTEGER NOT NULL DEFAULT 0,
    last_reset TEXT
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    tier TEXT NOT NULL,
    amount_stars INTEGER NOT NULL,
    payment_date INTEGER NOT NULL,
    tier_until INTEGER
);
"""

# Which counter a download kind spends.
QUOTA_COLUMN = {"video": "videos_today", "photo": "photos_today"}


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _now_ts() -> int:
    return int(time.time())


class Database:
    def __init__(self, path: str):
        self.path = path
        self._db: aiosqlite.Connection | None = None

    async def init(self) -> None:
        """Create directories/tables. Called once at bot startup."""
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    # -- users ---------------------------------------------------------

    async def get_user(self, user_id: int, username: str | None = None) -> dict:
        """Return the user row, creating it on first sight."""
        async with self._db.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            await self._db.execute(
                "INSERT INTO users (user_id, username, tier, last_reset) "
                "VALUES (?, ?, 'free', ?)",
                (user_id, username, _today()),
            )
            await self._db.commit()
            return {
                "user_id": user_id,
                "username": username,
                "tier": "free",
                "tier_until": None,
                "videos_today": 0,
                "photos_today": 0,
                "last_reset": _today(),
            }
        if username and row["username"] != username:
            await self._db.execute(
                "UPDATE users SET username = ? WHERE user_id = ?",
                (username, user_id),
            )
            await self._db.commit()
        return dict(row)

    async def _refresh_tier(self, user: dict) -> dict:
        """Drop a paid tier back to free if it expired."""
        until = user.get("tier_until")
        if user["tier"] != "free" and until and until <= _now_ts():
            await self._db.execute(
                "UPDATE users SET tier = 'free', tier_until = NULL WHERE user_id = ?",
                (user["user_id"],),
            )
            await self._db.commit()
            user["tier"] = "free"
            user["tier_until"] = None
        return user

    async def _reset_if_new_day(self, user: dict) -> dict:
        today = _today()
        if user["last_reset"] != today:
            await self._db.execute(
                "UPDATE users SET videos_today = 0, photos_today = 0, last_reset = ? "
                "WHERE user_id = ?",
                (today, user["user_id"]),
            )
            await self._db.commit()
            user["videos_today"] = 0
            user["photos_today"] = 0
            user["last_reset"] = today
        return user

    async def fresh_user(self, user_id: int, username: str | None = None) -> dict:
        """get_user + expiry refresh + daily reset, in one call."""
        user = await self.get_user(user_id, username)
        user = await self._refresh_tier(user)
        return await self._reset_if_new_day(user)

    async def tier_of(self, user_id: int) -> str:
        user = await self.fresh_user(user_id)
        return user["tier"]

    async def tier_until(self, user_id: int) -> int | None:
        user = await self.fresh_user(user_id)
        return user["tier_until"] if user["tier"] != "free" else None

    # -- quotas --------------------------------------------------------

    async def quota_remaining(self, user_id: int, kind: str, limit: int) -> int:
        """Downloads left today for this kind ('video' or 'photo')."""
        user = await self.fresh_user(user_id)
        used = user[QUOTA_COLUMN[kind]]
        return max(0, limit - used)

    async def use_quota(self, user_id: int, kind: str, limit: int) -> tuple[bool, int]:
        """Spend one download of this kind. Returns (allowed, remaining)."""
        user = await self.fresh_user(user_id)
        column = QUOTA_COLUMN[kind]
        if user[column] >= limit:
            return False, 0
        await self._db.execute(
            f"UPDATE users SET {column} = {column} + 1 WHERE user_id = ?",
            (user_id,),
        )
        await self._db.commit()
        return True, limit - user[column] - 1

    async def refund_quota(self, user_id: int, kind: str) -> None:
        """Give one download back (used when a download fails after charging)."""
        column = QUOTA_COLUMN[kind]
        await self._db.execute(
            f"UPDATE users SET {column} = MAX(0, {column} - 1) WHERE user_id = ?",
            (user_id,),
        )
        await self._db.commit()

    # -- tiers / payments ----------------------------------------------

    async def set_tier(self, user_id: int, tier: str, days: int) -> int:
        """Activate (or extend) a paid tier. Returns the new expiry timestamp."""
        user = await self.fresh_user(user_id)
        base = max(_now_ts(), user["tier_until"] or 0)
        new_until = base + days * 86400
        await self._db.execute(
            "UPDATE users SET tier = ?, tier_until = ? WHERE user_id = ?",
            (tier, new_until, user_id),
        )
        await self._db.commit()
        return new_until

    async def add_payment(
        self, user_id: int, plan: str, tier: str, amount_stars: int,
        tier_until: int | None,
    ) -> int:
        async with self._db.execute(
            "INSERT INTO payments (user_id, plan, tier, amount_stars, payment_date, "
            "tier_until) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, plan, tier, amount_stars, _now_ts(), tier_until),
        ) as cur:
            payment_id = cur.lastrowid
        await self._db.commit()
        return payment_id

    async def payment_history(self, user_id: int, limit: int = 10) -> list[dict]:
        async with self._db.execute(
            "SELECT * FROM payments WHERE user_id = ? ORDER BY payment_date DESC LIMIT ?",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
