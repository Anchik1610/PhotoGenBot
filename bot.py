"""Telegram-бот-художник Cloudflare Workers AI, без сторонних пакетов."""
from __future__ import annotations

import argparse
import logging
import re
import time

from cloudflare_ai import CloudflareError, generate_image, translate_prompt
from config import Config
from limits import UsageStore, utc_day
from telegram_api import TelegramClient, TelegramError

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
LOG = logging.getLogger("artbot")

STYLES = {
    "normal": ("Обычный", ""),
    "painting": ("Живопись", "traditional oil painting textures, brushstrokes, canvas grain"),
    "anime": ("Аниме", "anime-inspired 2D rendering, clean line work and cel shading applied to the described SUBJECT, not an anime character unless the user requested a character"),
    "fantasy": ("Фэнтези", "fantasy art treatment with atmospheric lighting; keep the specified subject unchanged"),
    "photo": ("Реализм", "photorealistic detail, natural lighting and real material textures"),
    "pixel": ("Пиксель-арт", "pixel art, clean blocky pixels, retro game visual language"),
}

# Размеры поддерживаются FLUX.2 klein 4B (256–1920 по каждой стороне).
FORMATS = {
    "square": ("Квадрат 1:1", 768, 768),
    "portrait": ("Вертикальный 9:16", 576, 1024),
    "landscape": ("Горизонтальный 16:9", 1024, 576),
}

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": "🎭 Стили"}, {"text": "📐 Формат"}],
        [{"text": "🔁 Повторить"}, {"text": "📊 Мой лимит"}],
        [{"text": "🎁 Пригласить друга"}, {"text": "ℹ️ Помощь"}],
        [{"text": "🎨 Пример запроса"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

HELP = (
    "🎨 Отправь описание — я сгенерирую картинку через Cloudflare.\n\n"
    "Команды:\n"
    "/start — начать (или принять приглашение)\n"
    "/generate описание — создать картинку\n"
    "/style — выбрать стиль\n"
    "/format — формат 1:1, 9:16 или 16:9 (для FLUX.2)\n"
    "/repeat — ещё одна версия последней картинки\n"
    "/limit — дневные попытки и бонусы\n"
    "/invite — личная реферальная ссылка\n"
    "/help — помощь\n\n"
    "При каждом повторе тратится новый запрос. Русский текст переводится в Cloudflare "
    "(отдельный расход квоты). Лимиты бота обновляются в 00:00 UTC. "
    "Реферальные бонусы не отменяют общий лимит Cloudflare."
)


def style_keyboard() -> dict:
    keys = list(STYLES)
    return {"inline_keyboard": [[
        {"text": STYLES[k][0], "callback_data": "style:" + k}
        for k in keys[i:i + 2]
    ] for i in range(0, len(keys), 2)]}


def format_keyboard() -> dict:
    return {"inline_keyboard": [
        [{"text": label, "callback_data": "format:" + fmt_id}]
        for fmt_id, (label, _, _) in FORMATS.items()
    ]}


def regenerate_keyboard(token: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "🔁 Ещё вариант", "callback_data": "regen:" + token}
    ]]}


def make_prompt(user_prompt: str, style: str) -> str:
    """Стиль не должен менять объекты на картинке."""
    text = user_prompt.strip()
    if not 1 <= len(text) <= 1800:
        raise ValueError("Описание должно содержать от 1 до 1800 символов")
    style_text = STYLES.get(style, STYLES["normal"])[1]
    if not style_text:
        return text
    result = (
        f"MAIN SUBJECT AND SCENE: {text}\n"
        "Keep the identity and number of main subjects exactly as the user described. "
        "The art style must NOT add new people, faces, hair, human bodies, animals, "
        "or character traits unless the user asked for them. "
        f"VISUAL STYLE ONLY: {style_text}."
    )
    if len(result) > 2048:
        raise ValueError("Описание вместе со стилем слишком длинное")
    return result


def needs_translation(text: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", text))


class ArtBot:
    def __init__(self, config: Config, telegram=None, store=None, bot_username: str | None = None):
        self.config = config
        self.telegram = telegram if telegram is not None else TelegramClient(config.telegram_token)
        self.store = store if store is not None else UsageStore(config.db_path)
        self.bot_username = bot_username

    def process(self, update: dict) -> None:
        callback = update.get("callback_query")
        if callback:
            self._on_callback(callback)
            return
        message = update.get("message")
        if not message or message.get("chat", {}).get("type") != "private":
            return
        chat_id = message["chat"]["id"]
        user_id = message.get("from", {}).get("id")
        if not isinstance(user_id, int):
            return
        text = (message.get("text") or "").strip()
        if not text:
            self.store.register_user(user_id)
            self.telegram.send_text(chat_id, "Напиши описание текстом, и я создам картинку.")
            return
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()

        if command == "/start":
            token = argument.strip()[4:] if argument.strip().startswith("ref_") else None
            registered_with_inviter = self.store.register_user(user_id, token)
            greeting = "Привет!\n\n" + HELP
            if registered_with_inviter:
                greeting = "🎁 Приглашение принято!\n\n" + greeting
            self.telegram.send_text(chat_id, greeting, reply_markup=MAIN_KEYBOARD)
            return
        self.store.register_user(user_id)

        if command == "/help" or text == "ℹ️ Помощь":
            self.telegram.send_text(chat_id, HELP, reply_markup=MAIN_KEYBOARD)
        elif command == "/limit" or text == "📊 Мой лимит":
            self._show_limit(chat_id, user_id)
        elif command == "/style" or text == "🎭 Стили":
            style = self.store.get_style(user_id)
            name = STYLES.get(style, STYLES["normal"])[0]
            self.telegram.send_text(chat_id, "🎭 Сейчас: " + name + ". Выбери стиль:",
                                    reply_markup=style_keyboard())
        elif command == "/format" or text == "📐 Формат":
            self._show_formats(chat_id, user_id)
        elif command == "/repeat" or text == "🔁 Повторить":
            last = self.store.last_generation(user_id)
            if not last:
                self.telegram.send_text(chat_id, "Пока нечего повторять. Сначала создай картинку.")
            else:
                self._generate(chat_id, user_id, last[0], style=last[1], format_id=last[2])
        elif command == "/invite" or text == "🎁 Пригласить друга":
            self._show_invite(chat_id, user_id)
        elif text == "🎨 Пример запроса":
            self.telegram.send_text(chat_id,
                "Попробуй: Волшебный лес с сияющими цветами и маленьким домиком, мягкий вечерний свет")
        elif command == "/generate":
            if argument.strip():
                self._generate(chat_id, user_id, argument)
            else:
                self.telegram.send_text(chat_id, "Используй /generate описание или просто отправь текст.")
        elif command.startswith("/"):
            self.telegram.send_text(chat_id, "Неизвестная команда. Используй /help.")
        else:
            self._generate(chat_id, user_id, text)

    def _show_formats(self, chat_id: int, user_id: int) -> None:
        if self.config.image_model != "flux2-klein-4b":
            self.telegram.send_text(chat_id,
                "📐 Выбор формата поддерживается только FLUX.2 klein 4B. "
                "Сейчас выбран FLUX.1 schnell: он не принимает width/height через этот API.")
            return
        current = self.store.get_format(user_id)
        label = FORMATS.get(current, FORMATS["square"])[0]
        self.telegram.send_text(chat_id, "📐 Сейчас: " + label + ". Выбери формат:",
                                reply_markup=format_keyboard())

    def _show_limit(self, chat_id: int, user_id: int) -> None:
        used, total = self.store.counters(user_id)
        bank, rewards = self.store.referral_stats(user_id)
        free_left = max(0, self.config.daily_per_user - used)
        global_left = max(0, self.config.daily_global - total)
        actual_left = min(global_left, free_left + bank)
        self.telegram.send_text(chat_id,
            f"📊 Генерации за сегодня: {used}.\n"
            f"Бесплатный дневной лимит: {self.config.daily_per_user}.\n"
            f"Дневных попыток осталось: {free_left}.\n"
            f"🎁 Бонусных попыток на балансе: {bank}.\n"
            f"Наград за друзей получено: {rewards}/{self.config.referral_max_rewards}.\n"
            f"Общая квота бота на сегодня: осталось {global_left}.\n"
            f"Ты можешь сделать сейчас: {actual_left} генераций.\n"
            "Обновление дневного лимита — 00:00 UTC. Бонусы сохраняются.")

    def _show_invite(self, chat_id: int, user_id: int) -> None:
        if not self.bot_username:
            try:
                info = self.telegram.call("getMe")
                self.bot_username = info.get("username") if isinstance(info, dict) else None
            except TelegramError:
                self.bot_username = None
        if not self.bot_username or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", self.bot_username):
            self.telegram.send_text(chat_id, "Не удалось получить имя бота для ссылки. Попробуй позже.")
            return
        code = self.store.referral_code(user_id)
        url = f"https://t.me/{self.bot_username}?start=ref_{code}"
        bonus, awarded = self.store.referral_stats(user_id)
        self.telegram.send_text(chat_id,
            "🎁 Твоя ссылка для приглашения:\n" + url + "\n\n"
            f"За первую успешную генерацию нового друга ты получишь "
            f"{self.config.referral_bonus} бонусн. генерац. "
            f"(не больше {self.config.referral_max_rewards} наград всего).\n"
            "Самоприглашение и повторные /start не учитываются. "
            "Бонусы не увеличивают общую квоту Cloudflare.\n"
            f"Начислено наград: {awarded}. Бонусов на балансе: {bonus}.")

    def _on_callback(self, callback: dict) -> None:
        callback_id = callback.get("id")
        user_id = callback.get("from", {}).get("id")
        chat = callback.get("message", {}).get("chat", {})
        data = callback.get("data", "")
        if chat.get("type") != "private" or not isinstance(user_id, int) or chat.get("id") != user_id:
            self._answer_callback(callback_id, "Кнопка доступна только в личном чате")
            return
        self.store.register_user(user_id)
        if data.startswith("style:"):
            style = data[6:]
            if style not in STYLES:
                self._answer_callback(callback_id, "Неизвестный стиль")
                return
            self.store.set_style(user_id, style)
            self._answer_callback(callback_id, "Стиль: " + STYLES[style][0])
            self.telegram.send_text(chat["id"], "✅ Стиль: " + STYLES[style][0])
        elif data.startswith("format:"):
            fmt_id = data[7:]
            if self.config.image_model != "flux2-klein-4b":
                self._answer_callback(callback_id, "Для этого нужна модель FLUX.2")
                return
            if fmt_id not in FORMATS:
                self._answer_callback(callback_id, "Неизвестный формат")
                return
            self.store.set_format(user_id, fmt_id)
            self._answer_callback(callback_id, "Формат: " + FORMATS[fmt_id][0])
            self.telegram.send_text(chat["id"], "✅ Формат: " + FORMATS[fmt_id][0])
        elif data.startswith("regen:"):
            saved = self.store.get_generation(user_id, data[6:])
            if saved is None:
                self._answer_callback(callback_id, "Картинка не найдена или устарела")
                return
            self._answer_callback(callback_id, "Генерирую ещё один вариант…")
            self._generate(chat["id"], user_id, saved[0], style=saved[1], format_id=saved[2])
        else:
            self._answer_callback(callback_id, "Неизвестная кнопка")

    def _answer_callback(self, callback_id, text: str) -> None:
        if callback_id:
            self.telegram.call("answerCallbackQuery", {
                "callback_query_id": callback_id, "text": text[:200]})

    def _generate(self, chat_id: int, user_id: int, user_prompt: str, *,
                  style: str | None = None, format_id: str | None = None) -> None:
        style = style or self.store.get_style(user_id)
        format_id = format_id or self.store.get_format(user_id)
        if style not in STYLES:
            style = "normal"
        if format_id not in FORMATS:
            format_id = "square"
        try:
            make_prompt(user_prompt, style)  # Проверка до расхода квоты
        except ValueError as error:
            self.telegram.send_text(chat_id, "⚠️ " + str(error))
            return

        day = utc_day()
        status, used_bonus = self.store.reserve_with_bonus(
            user_id, self.config.daily_per_user, self.config.daily_global, day)
        if status == "user":
            self.telegram.send_text(chat_id,
                "⚠️ Лимит личных генераций и бонусов исчерпан. /invite — получить бонусы.")
            return
        if status == "global":
            self.telegram.send_text(chat_id,
                "⚠️ Общий лимит бота исчерпан. Бонусные попытки не могут его обойти.")
            return
        try:
            self.telegram.call("sendChatAction", {"chat_id": chat_id, "action": "upload_photo"})
        except TelegramError:
            LOG.warning("Не удалось показать статус генерации")
        try:
            translated = user_prompt
            if self.config.translate_ru and needs_translation(user_prompt):
                translated = translate_prompt(user_prompt,
                    self.config.cloudflare_account_id, self.config.cloudflare_api_token)
            prompt = make_prompt(translated, style)
            # FLUX.1 не поддерживает передачу размеров. Не обещаем 9:16/16:9.
            if self.config.image_model == "flux2-klein-4b":
                _, width, height = FORMATS[format_id]
            else:
                width, height = self.config.image_width, self.config.image_height
            image = generate_image(
                prompt, self.config.cloudflare_account_id, self.config.cloudflare_api_token,
                self.config.steps, model=self.config.image_model, width=width, height=height)
        except CloudflareError as error:
            self.store.refund_with_bonus(user_id, day, used_bonus)
            if error.status_code in (401, 403):
                msg = "Не удалось авторизоваться в Cloudflare. Проверь API-ключ."
            elif error.status_code == 429:
                msg = "Cloudflare ограничил запросы. Попробуй позднее."
            else:
                msg = "Cloudflare не смог сгенерировать картинку. Попробуй позднее."
            self.telegram.send_text(chat_id, "⚠️ " + msg)
            LOG.warning("Ошибка Cloudflare: HTTP %s", error.status_code)
            return
        except Exception:
            self.store.refund_with_bonus(user_id, day, used_bonus)
            LOG.exception("Неожиданная ошибка генерации (промпт не логируется)")
            self.telegram.send_text(chat_id, "⚠️ Ошибка генерации. Попробуй позднее.")
            return

        # Успешный ответ Cloudflare расходует квоту даже при ошибке доставки в Telegram.
        token = self.store.save_generation(user_id, user_prompt, style, format_id)
        try:
            self.store.reward_referrer(user_id, self.config.referral_bonus,
                                       self.config.referral_max_rewards)
        except Exception:
            LOG.exception("Ошибка начисления реферального бонуса")
        caption = "🎨 Готово! Стиль: " + STYLES[style][0]
        if self.config.image_model == "flux2-klein-4b":
            caption += ". Формат: " + FORMATS[format_id][0]
        self.telegram.send_photo(chat_id, image, caption,
                                 reply_markup=regenerate_keyboard(token))


def run(config: Config) -> None:
    bot = ArtBot(config)
    me = bot.telegram.call("getMe")
    bot.bot_username = me.get("username")
    LOG.info("Запуск Telegram-бота @%s", bot.bot_username or "unknown")
    bot.telegram.call("deleteWebhook", {"drop_pending_updates": False})
    try:
        bot.telegram.call("setMyCommands", {"commands": [
            {"command": "start", "description": "Запуск"},
            {"command": "generate", "description": "Создать картинку"},
            {"command": "style", "description": "Выбрать стиль"},
            {"command": "format", "description": "Выбрать формат"},
            {"command": "repeat", "description": "Ещё один вариант"},
            {"command": "limit", "description": "Личные попытки и бонусы"},
            {"command": "invite", "description": "Пригласить друга"},
            {"command": "help", "description": "Помощь"},
        ]})
    except TelegramError:
        LOG.warning("Не удалось зарегистрировать команды")
    offset = None
    while True:
        try:
            for update in bot.telegram.get_updates(offset, timeout=25):
                offset = update["update_id"] + 1
                try:
                    bot.process(update)
                except (TelegramError, OSError):
                    LOG.warning("Ошибка Telegram при доставке; обновление пропущено")
                except Exception:
                    LOG.exception("Ошибка обработки обновления")
        except TelegramError as error:
            LOG.warning("Ошибка соединения с Telegram: %s; повтор через 5 секунд", error)
            time.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram-бот для генерации изображений")
    parser.add_argument("--check", action="store_true", help="Проверить конфигурацию без сети")
    args = parser.parse_args()
    try:
        config = Config.from_env()
    except ValueError as error:
        parser.exit(2, f"Ошибка настройки: {error}\n")
    if args.check:
        print("Настройки найдены, ключи не выводятся. API-запросы не выполнялись.")
        print(f"База данных: {config.db_path}")
        print(f"Лимиты в сутки: {config.daily_per_user} / пользователь, {config.daily_global} / бот")
        print(f"Реферальный бонус: {config.referral_bonus} за друга, максимум {config.referral_max_rewards} наград")
        print(f"Модель: {config.image_model}")
        print(f"Русский перевод: {'включён' if config.translate_ru else 'выключен'}")
        return
    try:
        run(config)
    except KeyboardInterrupt:
        print("\nБот остановлен")
    except TelegramError as error:
        parser.exit(1, f"Ошибка Telegram: {error}\n")


if __name__ == "__main__":
    main()
