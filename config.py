"""Простая загрузка .env без сторонних библиотек."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Поддерживает строки KEY=VALUE и кавычки; переменные окружения приоритетнее."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def positive_int(name: str, default: int, maximum: int) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} должен быть целым числом") from None
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} должен быть от 1 до {maximum}")
    return value


@dataclass(frozen=True)
class Config:
    telegram_token: str
    cloudflare_account_id: str
    cloudflare_api_token: str
    daily_per_user: int
    daily_global: int
    steps: int
    db_path: Path
    image_model: str = "flux2-klein-4b"
    image_width: int = 768
    image_height: int = 768
    translate_ru: bool = True
    referral_bonus: int = 1
    referral_max_rewards: int = 10

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv()
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        cf_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
        missing = [key for key, value in (
            ("TELEGRAM_BOT_TOKEN", token),
            ("CLOUDFLARE_ACCOUNT_ID", account),
            ("CLOUDFLARE_API_TOKEN", cf_token),
        ) if not value]
        if missing:
            raise ValueError("Заполни .env: " + ", ".join(missing))
        db_path = Path(os.environ.get("DATABASE_PATH", "data/usage.sqlite3"))
        if not db_path.is_absolute():
            db_path = ROOT / db_path
        return cls(
            telegram_token=token,
            cloudflare_account_id=account,
            cloudflare_api_token=cf_token,
            daily_per_user=positive_int("DAILY_PER_USER", 3, 1000),
            daily_global=positive_int("DAILY_GLOBAL", 60, 100000),
            steps=positive_int("GENERATION_STEPS", 4, 8),
            db_path=db_path,
            image_model=_image_model(),
            image_width=positive_int("IMAGE_WIDTH", 768, 1920),
            image_height=positive_int("IMAGE_HEIGHT", 768, 1920),
            translate_ru=_enabled("TRANSLATE_RU", True),
            referral_bonus=positive_int("REFERRAL_BONUS", 1, 10),
            referral_max_rewards=positive_int("REFERRAL_MAX_REWARDS", 10, 100),
        )


def _image_model() -> str:
    value = os.environ.get("IMAGE_MODEL", "flux2-klein-4b").strip()
    if value not in ("flux2-klein-4b", "flux1-schnell"):
        raise ValueError("IMAGE_MODEL должен быть flux2-klein-4b или flux1-schnell")
    return value


def _enabled(name: str, default: bool) -> bool:
    value = os.environ.get(name, "1" if default else "0").strip().lower()
    if value not in ("1", "0", "yes", "no", "true", "false"):
        raise ValueError(f"{name} должен быть 1 или 0")
    return value in ("1", "yes", "true")
