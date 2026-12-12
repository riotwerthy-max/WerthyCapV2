import os
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

DB_PATH = os.getenv(
    "DB_PATH",
    str(Path(__file__).resolve().parent / "data" / "werthycap.db"),
)


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                free_requests INTEGER NOT NULL DEFAULT 1,
                unlimited INTEGER NOT NULL DEFAULT 0,
                referred_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor = await db.execute("PRAGMA table_info(users)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "daily_used_date" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN daily_used_date TEXT")
        if "bonus_requests" not in columns:
            await db.execute(
                "ALTER TABLE users ADD COLUMN bonus_requests INTEGER NOT NULL DEFAULT 0"
            )
            if "free_requests" in columns:
                await db.execute("""
                    UPDATE users
                    SET bonus_requests = MAX(COALESCE(free_requests, 0) - 1, 0)
                """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                charge_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'XTR',
                payload TEXT NOT NULL DEFAULT 'werthy_unlimited_100',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.commit()


async def register_user(user_id: int, referrer_id: int | None = None) -> tuple[bool, bool]:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
        if await cursor.fetchone():
            await db.commit()
            return False, False

        if referrer_id == user_id:
            referrer_id = None
        if referrer_id:
            cursor = await db.execute("SELECT user_id FROM users WHERE user_id = ?", (referrer_id,))
            if not await cursor.fetchone():
                referrer_id = None

        await db.execute("""
            INSERT INTO users
                (user_id, free_requests, unlimited, referred_by, daily_used_date, bonus_requests)
            VALUES (?, 1, 0, ?, NULL, 0)
        """, (user_id, referrer_id))

        awarded = False
        if referrer_id:
            await db.execute(
                "UPDATE users SET bonus_requests = bonus_requests + 1 WHERE user_id = ?",
                (referrer_id,),
            )
            awarded = True
        await db.commit()
        return True, awarded


async def get_user(user_id: int) -> dict:
    await register_user(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT user_id, unlimited, daily_used_date, bonus_requests FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Не удалось создать пользователя в базе данных.")
        return {
            "user_id": row["user_id"],
            "unlimited": bool(row["unlimited"]),
            "daily_available": row["daily_used_date"] != _today(),
            "bonus_requests": int(row["bonus_requests"] or 0),
        }


async def consume_request(user_id: int) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT unlimited, daily_used_date, bonus_requests FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            await db.execute(
                "INSERT INTO users (user_id, free_requests, unlimited, daily_used_date, bonus_requests) "
                "VALUES (?, 1, 0, NULL, 0)",
                (user_id,),
            )
            unlimited, used_date, bonuses = 0, None, 0
        else:
            unlimited, used_date, bonuses = row

        if unlimited:
            await db.commit()
            return "unlimited"
        if used_date != _today():
            await db.execute(
                "UPDATE users SET daily_used_date = ? WHERE user_id = ?",
                (_today(), user_id),
            )
            await db.commit()
            return "daily"
        if bonuses > 0:
            await db.execute(
                "UPDATE users SET bonus_requests = bonus_requests - 1 WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()
            return "bonus"
        await db.commit()
        return None


async def refund_request(user_id: int, credit_type: str | None) -> None:
    if credit_type == "daily":
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users SET daily_used_date = NULL WHERE user_id = ? AND daily_used_date = ?",
                (user_id, _today()),
            )
            await db.commit()
    elif credit_type == "bonus":
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users SET bonus_requests = bonus_requests + 1 WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()


async def activate_unlimited(
    user_id: int,
    charge_id: str,
    amount: int,
    currency: str,
    payload: str,
) -> bool:
    if amount != 100 or currency != "XTR" or payload != "werthy_unlimited_100":
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute("""
            INSERT OR IGNORE INTO payments (charge_id, user_id, amount, currency, payload)
            VALUES (?, ?, ?, ?, ?)
        """, (charge_id, user_id, amount, currency, payload))
        inserted = cursor.rowcount == 1
        if inserted:
            await db.execute("""
                INSERT INTO users (user_id, free_requests, unlimited, daily_used_date, bonus_requests)
                VALUES (?, 1, 1, NULL, 0)
                ON CONFLICT(user_id) DO UPDATE SET unlimited = 1
            """, (user_id,))
        await db.commit()
        return inserted


async def referral_count(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        return int(row[0] if row else 0)


async def set_unlimited(user_id: int, enabled: bool = True) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO users (user_id, free_requests, unlimited, daily_used_date, bonus_requests) "
            "VALUES (?, 1, ?, NULL, 0) "
            "ON CONFLICT(user_id) DO UPDATE SET unlimited = excluded.unlimited",
            (user_id, 1 if enabled else 0),
        )
        await db.commit()


async def add_bonus_requests(user_id: int, amount: int = 1) -> None:
    if amount < 1 or amount > 5:
        raise ValueError("Invalid bonus amount")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO users (user_id, free_requests, unlimited, daily_used_date, bonus_requests) "
            "VALUES (?, 1, 0, NULL, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET bonus_requests = bonus_requests + excluded.bonus_requests",
            (user_id, amount),
        )
        await db.commit()


async def user_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        row = await cursor.fetchone()
        return int(row[0] if row else 0)
