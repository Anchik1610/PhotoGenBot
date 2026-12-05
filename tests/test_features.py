"""Формат, регенерация, квоты и реферальная защита (без сетевых запросов)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import ArtBot, FORMATS, regenerate_keyboard
from cloudflare_ai import CloudflareError
from config import Config
from limits import UsageStore
from telegram_api import TelegramClient

JPEG = b"\xff\xd8\xff\xe0MOCK-IMAGE\xff\xd9"


class FakeTelegram:
    def __init__(self):
        self.texts = []
        self.photos = []
        self.calls = []

    def send_text(self, chat_id, text, reply_markup=None):
        self.texts.append((chat_id, text, reply_markup))

    def send_photo(self, chat_id, image, caption="", reply_markup=None):
        self.photos.append((chat_id, image, caption, reply_markup))

    def call(self, method, payload=None):
        self.calls.append((method, payload))
        if method == "getMe":
            return {"username": "my_art_bot"}
        return True


class TestFeatures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dbfile = Path(self.tmp.name) / "usage.sqlite3"
        self.tg = FakeTelegram()
        self.cfg = Config("telegram", "account", "cf-secret", 2, 6, 4, self.dbfile)
        self.bot = ArtBot(self.cfg, telegram=self.tg, bot_username="my_art_bot")

    @staticmethod
    def msg(user, text):
        return {"message": {"chat": {"id": user, "type": "private"},
                            "from": {"id": user}, "text": text}}

    @staticmethod
    def cb(user, data):
        return {"callback_query": {
            "id": "callback_1", "from": {"id": user}, "data": data,
            "message": {"chat": {"id": user, "type": "private"}}
        }}

    def test_selection_and_ratios(self):
        self.bot.process(self.msg(20, "/format"))
        k = self.tg.texts[-1][2]["inline_keyboard"]
        self.assertEqual(len(k), 3)
        self.assertEqual(set(FORMATS), {"square", "portrait", "landscape"})
        self.bot.process(self.cb(20, "format:portrait"))
        self.assertEqual(self.bot.store.get_format(20), "portrait")
        with patch("bot.generate_image", return_value=JPEG) as gen:
            self.bot.process(self.msg(20, "an orange"))
        self.assertEqual(gen.call_args.kwargs["width"], 576)
        self.assertEqual(gen.call_args.kwargs["height"], 1024)
        self.assertIn("9:16", self.tg.photos[-1][2])
        self.assertIn("regen:", self.tg.photos[-1][3]["inline_keyboard"][0][0]["callback_data"])

    def test_landscape_dimensions(self):
        self.bot.process(self.cb(22, "format:landscape"))
        with patch("bot.generate_image", return_value=JPEG) as gen:
            self.bot.process(self.msg(22, "a mountain"))
        self.assertEqual((gen.call_args.kwargs["width"], gen.call_args.kwargs["height"]), (1024,576))

    def test_flux1_reports_unsupported_format(self):
        cfg = Config("telegram", "acc", "key", 3, 6, 4, self.dbfile, image_model="flux1-schnell")
        other = ArtBot(cfg, telegram=self.tg, store=self.bot.store)
        other.process(self.msg(22, "/format"))
        self.assertIn("только FLUX.2", self.tg.texts[-1][1])
        other.process(self.cb(22, "format:landscape"))
        self.assertEqual(other.store.get_format(22), "square")

    def test_repeat_uses_original_prompt_style_and_ratio(self):
        self.bot.process(self.cb(24, "style:anime"))
        self.bot.process(self.cb(24, "format:portrait"))
        with patch("bot.generate_image", return_value=JPEG) as gen:
            self.bot.process(self.msg(24, "a sandwich"))
            old_button = self.tg.photos[-1][3]["inline_keyboard"][0][0]["callback_data"]
            self.bot.process(self.cb(24, "style:normal"))
            self.bot.process(self.cb(24, "format:landscape"))
            self.bot.process(self.cb(24, old_button))
        self.assertEqual(gen.call_count, 2)
        self.assertIn("a sandwich", gen.call_args.args[0])
        self.assertIn("anime", gen.call_args.args[0])
        self.assertEqual(gen.call_args.kwargs["width"], 576)
        self.assertEqual(self.bot.store.counters(24)[0], 2)
        self.assertEqual(len(self.tg.photos), 2)

    def test_other_user_cannot_repeat(self):
        with patch("bot.generate_image", return_value=JPEG) as gen:
            self.bot.process(self.msg(100, "blue sky"))
            button = self.tg.photos[-1][3]["inline_keyboard"][0][0]["callback_data"]
            self.bot.process(self.cb(101, button))
            self.assertEqual(gen.call_count, 1)
        self.assertIn("не найдена", self.tg.calls[-1][1]["text"])

    def test_repeat_last_command(self):
        with patch("bot.generate_image", return_value=JPEG) as gen:
            self.bot.process(self.msg(100, "flying balloon"))
            self.bot.process(self.msg(100, "/repeat"))
        self.assertEqual(gen.call_count, 2)

    def test_repeat_without_prior_image(self):
        self.bot.process(self.msg(42, "/repeat"))
        self.assertIn("Пока нечего", self.tg.texts[-1][1])

    def test_referral_awarded_only_after_success_and_only_once(self):
        self.bot.process(self.msg(30, "/start"))
        self.bot.process(self.msg(30, "/invite"))
        link_msg = self.tg.texts[-1][1]
        self.assertIn("https://t.me/my_art_bot?start=ref_", link_msg)
        referral_code = self.bot.store.referral_code(30)
        self.bot.process(self.msg(31, "/start ref_" + referral_code))
        self.assertEqual(self.bot.store.referral_stats(30), (0,0))
        with patch("bot.generate_image", side_effect=CloudflareError("unavailable",429)):
            self.bot.process(self.msg(31, "castle"))
        self.assertEqual(self.bot.store.referral_stats(30), (0,0))
        with patch("bot.generate_image", return_value=JPEG):
            self.bot.process(self.msg(31, "castle"))
            self.bot.process(self.msg(31, "forest"))
        self.assertEqual(self.bot.store.referral_stats(30), (1,1))
        self.assertEqual(self.bot.store.counters(31)[0],2)
        # Дальнейшее /start не начисляет награду снова.
        self.bot.process(self.msg(31, "/start ref_" + referral_code))
        self.assertEqual(self.bot.store.referral_stats(30), (1,1))

    def test_invalid_and_self_referrals_ignored(self):
        self.bot.process(self.msg(50, "/start"))
        code = self.bot.store.referral_code(50)
        self.bot.process(self.msg(50, "/start ref_" + code))
        self.assertEqual(self.bot.store.referral_stats(50), (0,0))
        self.bot.process(self.msg(51, "/start ref_nonexistent"))
        with patch("bot.generate_image", return_value=JPEG):
            self.bot.process(self.msg(51, "clouds"))
        self.assertEqual(self.bot.store.referral_stats(50), (0,0))

    def test_already_registered_cannot_claim_invite_later(self):
        self.bot.process(self.msg(60, "/start"))
        self.bot.process(self.msg(61, "/start"))
        code = self.bot.store.referral_code(60)
        self.bot.process(self.msg(61, "/start ref_"+code))
        with patch("bot.generate_image", return_value=JPEG):
            self.bot.process(self.msg(61, "tree"))
        self.assertEqual(self.bot.store.referral_stats(60), (0,0))

    def test_bonus_usage_and_refund(self):
        store = self.bot.store
        store.register_user(100)
        store.register_user(101, store.referral_code(100))
        self.assertTrue(store.reward_referrer(101, 1, 10))
        self.assertFalse(store.reward_referrer(101, 1, 10))
        self.assertEqual(store.referral_stats(100),(1,1))
        self.assertEqual(store.reserve_with_bonus(100, 2, 6, "2026-11-28"), ("ok", False))
        self.assertEqual(store.reserve_with_bonus(100, 2, 6, "2026-11-28"), ("ok", False))
        self.assertEqual(store.reserve_with_bonus(100, 2, 6, "2026-11-28"), ("ok", True))
        self.assertEqual(store.referral_stats(100),(0,1))
        self.assertEqual(store.reserve_with_bonus(100, 2, 6, "2026-11-28"), ("user", False))
        store.refund_with_bonus(100, "2026-11-28", True)
        self.assertEqual(store.referral_stats(100), (1,1))
        self.assertEqual(store.counters(100,"2026-11-28"), (2,2))

    def test_bonus_does_not_override_global_quota(self):
        store = self.bot.store
        store.register_user(80)
        store.register_user(81, store.referral_code(80))
        store.reward_referrer(81,1,10)
        self.assertEqual(store.reserve_with_bonus(80,0,0,"2026-11-28"), ("global",False))
        self.assertEqual(store.referral_stats(80), (1,1))

    def test_referral_reward_cap(self):
        store = self.bot.store
        store.register_user(90)
        code = store.referral_code(90)
        for i in range(91,95):
            store.register_user(i, code)
            store.reward_referrer(i, 2, 2)
        self.assertEqual(store.referral_stats(90), (4,2))

    def test_db_survives_restart(self):
        self.bot.store.register_user(7)
        self.bot.store.set_format(7,"portrait")
        token = self.bot.store.save_generation(7, "bird", "anime", "portrait")
        new = UsageStore(self.dbfile)
        self.assertEqual(new.get_format(7), "portrait")
        self.assertEqual(new.get_generation(7,token), ("bird","anime","portrait"))
        self.assertIsNone(new.get_generation(8,token))

    def test_only_last_20_generations_saved(self):
        store = self.bot.store
        first = store.save_generation(400,"one","normal","square")
        for _ in range(20):
            store.save_generation(400, "new", "normal", "square")
        self.assertIsNone(store.get_generation(400,first))

    def test_repeated_generation_with_bonus_and_error_refunds(self):
        self.bot.store.register_user(100)
        self.bot.store.register_user(101, self.bot.store.referral_code(100))
        self.bot.store.reward_referrer(101,1,10)
        with patch("bot.generate_image", return_value=JPEG):
            self.bot.process(self.msg(100, "tree"))
            self.bot.process(self.msg(100, "/repeat"))
        self.assertEqual(self.bot.store.counters(100)[0],2)
        with patch("bot.generate_image", side_effect=CloudflareError("api fail",500)):
            self.bot.process(self.msg(100, "/repeat"))
        self.assertEqual(self.bot.store.counters(100)[0],2)
        self.assertEqual(self.bot.store.referral_stats(100), (1,1))

    def test_posting_format_keyboard_to_telegram(self):
        class Response:
            def __init__(self):
                self.headers={"Content-Type":"application/json"}
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self): return b'{"ok":true,"result":{}}'
        with patch("urllib.request.urlopen", return_value=Response()) as send:
            TelegramClient("test-key").send_photo(123, JPEG, "ready", regenerate_keyboard("123abc"))
        self.assertIn(b'reply_markup', send.call_args.args[0].data)
        self.assertIn(b'regen:123abc', send.call_args.args[0].data)


if __name__ == "__main__":
    unittest.main()
