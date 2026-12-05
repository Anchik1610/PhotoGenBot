"""SQLite: лимиты, форматы, история, безопасные одноразовые рефералы."""
from __future__ import annotations

import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class UsageStore:
    """Сохраняет данные в существующей БД проекта v2 без потери старой статистики."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS usage (
                day TEXT NOT NULL, user_id INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day, user_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS daily_global (
                day TEXT PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS styles (
                user_id INTEGER PRIMARY KEY, style TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS image_formats (
                user_id INTEGER PRIMARY KEY, format_id TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                referral_code TEXT NOT NULL UNIQUE,
                inviter_id INTEGER,
                rewarded INTEGER NOT NULL DEFAULT 0,
                bonus_balance INTEGER NOT NULL DEFAULT 0,
                referral_rewards INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS generations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                style TEXT NOT NULL,
                format_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_generations_user ON generations(user_id, id)")

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def counters(self, user_id: int, day: str | None = None) -> tuple[int, int]:
        day = day or utc_day()
        with self._connect() as db:
            a = db.execute("SELECT count FROM usage WHERE day=? AND user_id=?", (day, user_id)).fetchone()
            b = db.execute("SELECT count FROM daily_global WHERE day=?", (day,)).fetchone()
            return (a[0] if a else 0), (b[0] if b else 0)

    # Сохранён старый метод для совместимости с тестами v2.
    def reserve(self, user_id: int, per_user: int, global_max: int, day: str | None = None) -> str:
        status, _ = self.reserve_with_bonus(user_id, per_user, global_max, day, allow_bonus=False)
        return status

    def reserve_with_bonus(self, user_id: int, per_user: int, global_max: int,
                           day: str | None = None, *, allow_bonus: bool = True) -> tuple[str, bool]:
        """Резервирует запрос атомарно: (ok/user/global, потрачен_бонус)."""
        day = day or utc_day()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            a = db.execute("SELECT count FROM usage WHERE day=? AND user_id=?", (day, user_id)).fetchone()
            b = db.execute("SELECT count FROM daily_global WHERE day=?", (day,)).fetchone()
            used = a[0] if a else 0
            total = b[0] if b else 0
            if total >= global_max:
                return "global", False
            bonus_used = used >= per_user
            if bonus_used:
                if not allow_bonus:
                    return "user", False
                db.execute("""UPDATE users SET bonus_balance=bonus_balance-1
                    WHERE user_id=? AND bonus_balance>0""", (user_id,))
                if db.execute("SELECT changes()").fetchone()[0] != 1:
                    return "user", False
            db.execute("""INSERT INTO usage(day,user_id,count) VALUES (?,?,1)
                ON CONFLICT(day,user_id) DO UPDATE SET count=count+1""", (day, user_id))
            db.execute("""INSERT INTO daily_global(day,count) VALUES (?,1)
                ON CONFLICT(day) DO UPDATE SET count=count+1""", (day,))
            return "ok", bonus_used

    def refund(self, user_id: int, day: str | None = None) -> None:
        self.refund_with_bonus(user_id, day, False)

    def refund_with_bonus(self, user_id: int, day: str | None, used_bonus: bool) -> None:
        day = day or utc_day()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE usage SET count=count-1 WHERE day=? AND user_id=? AND count>0", (day, user_id))
            if db.execute("SELECT changes()").fetchone()[0] == 1:
                db.execute("UPDATE daily_global SET count=count-1 WHERE day=? AND count>0", (day,))
                if used_bonus:
                    db.execute("UPDATE users SET bonus_balance=bonus_balance+1 WHERE user_id=?", (user_id,))

    def get_style(self, user_id: int) -> str:
        with self._connect() as db:
            row = db.execute("SELECT style FROM styles WHERE user_id=?", (user_id,)).fetchone()
            return row[0] if row else "normal"

    def set_style(self, user_id: int, style: str) -> None:
        with self._connect() as db:
            db.execute("""INSERT INTO styles(user_id,style) VALUES (?,?)
                ON CONFLICT(user_id) DO UPDATE SET style=excluded.style""", (user_id, style))

    def get_format(self, user_id: int) -> str:
        with self._connect() as db:
            row = db.execute("SELECT format_id FROM image_formats WHERE user_id=?", (user_id,)).fetchone()
            return row[0] if row else "square"

    def set_format(self, user_id: int, format_id: str) -> None:
        with self._connect() as db:
            db.execute("""INSERT INTO image_formats(user_id,format_id) VALUES (?,?)
                ON CONFLICT(user_id) DO UPDATE SET format_id=excluded.format_id""", (user_id, format_id))

    def register_user(self, user_id: int, referral_code: str | None = None) -> bool:
        """Регистрирует только нового пользователя; код из /start нельзя применить позже.

        Возвращает True, когда зафиксирован валидный пригласивший.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone():
                return False
            inviter = None
            if referral_code:
                row = db.execute("SELECT user_id FROM users WHERE referral_code=?", (referral_code,)).fetchone()
                if row and row[0] != user_id:
                    inviter = row[0]
            # Код случайный, не содержит идентификаторов пользователя.
            token = secrets.token_urlsafe(12)
            db.execute("INSERT INTO users(user_id,referral_code,inviter_id) VALUES (?,?,?)",
                       (user_id, token, inviter))
            return inviter is not None

    def referral_code(self, user_id: int) -> str:
        self.register_user(user_id)
        with self._connect() as db:
            return db.execute("SELECT referral_code FROM users WHERE user_id=?", (user_id,)).fetchone()[0]

    def referral_stats(self, user_id: int) -> tuple[int, int]:
        """(неиспользованные бонусные генерации, число награждённых приглашений)."""
        with self._connect() as db:
            row = db.execute("SELECT bonus_balance,referral_rewards FROM users WHERE user_id=?", (user_id,)).fetchone()
            return (row[0], row[1]) if row else (0, 0)

    def reward_referrer(self, invitee_id: int, bonus_count: int, max_rewards: int) -> bool:
        """Начисляет награду приглашавшему за первую успешную генерацию, единожды."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT inviter_id,rewarded FROM users WHERE user_id=?", (invitee_id,)).fetchone()
            if not row or row[0] is None or row[1]:
                return False
            inviter_id = row[0]
            # Помечаем даже если приглашавший достиг лимита.
            db.execute("UPDATE users SET rewarded=1 WHERE user_id=?", (invitee_id,))
            db.execute("""UPDATE users SET bonus_balance=bonus_balance+?,
                referral_rewards=referral_rewards+1
                WHERE user_id=? AND user_id<>? AND referral_rewards<?""",
                (bonus_count, inviter_id, invitee_id, max_rewards))
            return db.execute("SELECT changes()").fetchone()[0] == 1

    def save_generation(self, user_id: int, prompt: str, style: str, format_id: str) -> str:
        """Сохраняет исходный запрос для кнопки «Ещё вариант», не само изображение."""
        token = secrets.token_hex(8)
        with self._connect() as db:
            db.execute("INSERT INTO generations(token,user_id,prompt,style,format_id) VALUES (?,?,?,?,?)",
                       (token, user_id, prompt, style, format_id))
            db.execute("""DELETE FROM generations WHERE user_id=? AND id NOT IN
                (SELECT id FROM generations WHERE user_id=? ORDER BY id DESC LIMIT 20)""",
                (user_id, user_id))
        return token

    def get_generation(self, user_id: int, token: str) -> tuple[str, str, str] | None:
        with self._connect() as db:
            row = db.execute("SELECT prompt,style,format_id FROM generations WHERE token=? AND user_id=?",
                             (token, user_id)).fetchone()
            return tuple(row) if row else None

    def last_generation(self, user_id: int) -> tuple[str, str, str] | None:
        with self._connect() as db:
            row = db.execute("""SELECT prompt,style,format_id FROM generations
                WHERE user_id=? ORDER BY id DESC LIMIT 1""", (user_id,)).fetchone()
            return tuple(row) if row else None
