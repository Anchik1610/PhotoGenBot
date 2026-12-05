"""Без сети и без настоящих ключей: проверка интеграции и лимитов."""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from bot import ArtBot, make_prompt, style_keyboard, needs_translation
from cloudflare_ai import CloudflareError, generate_image, image_format, translate_prompt
from config import Config
from limits import UsageStore
from telegram_api import TelegramClient

JPEG = b"\xff\xd8\xff\xe0FAKE-TEST-JPEG\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\nFAKE-TEST-PNG"


class FakeHTTPResponse:
    def __init__(self, body, content_type="application/json"):
        self.body = body
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=None):
        return self.body


class TestCloudflare(unittest.TestCase):
    def test_json_image_and_prompt(self):
        raw = json.dumps({"success": True, "result": {"image": base64.b64encode(JPEG).decode()}}).encode()
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(raw)) as open_mock:
            output = generate_image("  Lighthouse  ", "account123", "private", 4, model="flux1-schnell")
        self.assertEqual(output, JPEG)
        req = open_mock.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), {"prompt": "Lighthouse", "steps": 4})
        self.assertIn("/ai/run/@cf/black-forest-labs/flux-1-schnell", req.full_url)
        self.assertEqual(req.get_header("Authorization"), "Bearer private")

    def test_flux2_uses_multipart_and_image_bytes(self):
        data = json.dumps({"result": {"image": base64.b64encode(PNG).decode()}}).encode()
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(data)) as call:
            result = generate_image("an ordinary cheese sandwich", "id", "secret", width=768, height=768)
        self.assertEqual(result, PNG)
        req = call.call_args.args[0]
        self.assertIn("flux-2-klein-4b", req.full_url)
        self.assertTrue(req.get_header("Content-type").startswith("multipart/form-data; boundary="))
        self.assertIn(b"an ordinary cheese sandwich", req.data)
        self.assertIn(b'\r\n768\r\n', req.data)
        self.assertNotIn(b'filename', req.data)

    def test_russian_translation(self):
        data = json.dumps({"success": True, "result": {"translated_text": "a sandwich"}}).encode()
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(data)) as call:
            result = translate_prompt("бутерброд", "account", "secret")
        self.assertEqual(result, "a sandwich")
        req = call.call_args.args[0]
        self.assertIn("m2m100-1.2b", req.full_url)
        self.assertEqual(json.loads(req.data), {"text":"бутерброд", "source_lang":"ru", "target_lang":"en"})

    def test_translation_missing_result(self):
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(b'{"result":{}}')):
            with self.assertRaises(CloudflareError):
                translate_prompt("бутерброд", "account", "secret")

    def test_raw_png(self):
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(PNG, "image/png")):
            self.assertEqual(generate_image("forest", "id", "secret"), PNG)
        self.assertEqual(image_format(PNG), "png")

    def test_invalid_prompt(self):
        with self.assertRaises(ValueError):
            generate_image(" ", "id", "token")

    def test_invalid_steps(self):
        for bad in (True, 0, 9):
            with self.assertRaises(ValueError):
                generate_image("forest", "id", "token", bad)

    def test_http_429_no_secret_leak(self):
        err = urllib.error.HTTPError(url="https://sample.invalid", code=429,
                                     msg="quota", hdrs=None, fp=None)
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(CloudflareError) as cm:
                generate_image("forest", "id", "secret")
        self.assertEqual(cm.exception.status_code, 429)
        self.assertNotIn("secret", str(cm.exception))

    def test_malformed_base64(self):
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(b'{"result":{"image":"?"}}')):
            with self.assertRaises(CloudflareError):
                generate_image("forest", "id", "secret")

    def test_response_failure(self):
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(b'{"success":false,"errors":[]}')):
            with self.assertRaises(CloudflareError):
                generate_image("forest", "id", "secret")


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = UsageStore(Path(self.tmp.name) / "db" / "usage.sqlite3")

    def test_limit_and_refund(self):
        self.assertEqual(self.db.reserve(100, 2, 3, "2026-11-21"), "ok")
        self.assertEqual(self.db.reserve(100, 2, 3, "2026-11-21"), "ok")
        self.assertEqual(self.db.reserve(100, 2, 3, "2026-11-21"), "user")
        self.assertEqual(self.db.reserve(200, 2, 3, "2026-11-21"), "ok")
        self.assertEqual(self.db.reserve(201, 2, 3, "2026-11-21"), "global")
        self.db.refund(100, "2026-11-21")
        self.assertEqual(self.db.counters(100, "2026-11-21"), (1, 2))
        self.assertEqual(self.db.reserve(201, 2, 3, "2026-11-21"), "ok")
        self.assertEqual(self.db.counters(100, "2026-11-22"), (0, 0))

    def test_style_stored(self):
        self.assertEqual(self.db.get_style(100), "normal")
        self.db.set_style(100, "anime")
        self.assertEqual(self.db.get_style(100), "anime")
        self.assertEqual(UsageStore(self.db.path).get_style(100), "anime")


class TestTelegramTransport(unittest.TestCase):
    def test_send_photo_multipart(self):
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(b'{"ok":true,"result":{"message_id":1}}')) as call:
            client = TelegramClient("fake-token")
            result = client.send_photo(123, JPEG, "Готово")
        self.assertEqual(result["message_id"], 1)
        request = call.call_args.args[0]
        self.assertTrue(request.get_header("Content-type").startswith("multipart/form-data"))
        self.assertIn(b'filename="generated.jpg"', request.data)
        self.assertIn(JPEG, request.data)
        self.assertNotIn(b"fake-token", request.data)

    def test_send_text(self):
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(b'{"ok":true,"result":{}}')) as call:
            TelegramClient("fake-token").send_text(123, "Привет")
        request = call.call_args.args[0]
        self.assertEqual(json.loads(request.data)["text"], "Привет")
        self.assertTrue(request.full_url.endswith("/sendMessage"))


class FakeTelegramClient:
    def __init__(self):
        self.texts = []
        self.images = []
        self.calls = []

    def send_text(self, chat_id, text, reply_markup=None):
        self.texts.append((chat_id, text, reply_markup))

    def send_photo(self, chat_id, image, caption="", reply_markup=None):
        self.images.append((chat_id, image, caption, reply_markup))

    def call(self, method, payload=None):
        self.calls.append((method, payload))


class TestBot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.telegram = FakeTelegramClient()
        cfg = Config("tg-test", "account", "cf-secret", 1, 2, 4,
                     Path(self.tmp.name) / "usage.sqlite3")
        self.bot = ArtBot(cfg, telegram=self.telegram)

    @staticmethod
    def update(text, user_id=25):
        return {"message": {"chat": {"type": "private", "id": user_id},
                            "from": {"id": user_id}, "text": text}}

    def test_start_does_not_generate(self):
        with patch("bot.generate_image") as gen:
            self.bot.process(self.update("/start"))
            gen.assert_not_called()
        self.assertIn("Привет", self.telegram.texts[-1][1])

    def test_style_changes_and_affects_prompt(self):
        self.bot.process(self.update("/style"))
        self.assertIn("inline_keyboard", self.telegram.texts[-1][2])
        self.bot.process({"callback_query": {
            "id": "callback1", "data": "style:anime", "from": {"id": 25},
            "message": {"chat": {"id": 25, "type": "private"}},
        }})
        self.assertEqual(self.bot.store.get_style(25), "anime")
        self.assertIn("anime", make_prompt("castle", self.bot.store.get_style(25)))
        self.assertEqual(len(style_keyboard()["inline_keyboard"]), 3)

    def test_prompt_preserves_subject(self):
        self.assertTrue(needs_translation("Нарисуй бутерброд"))
        self.assertFalse(needs_translation("a sandwich"))
        prompt = make_prompt("a sandwich", "anime")
        self.assertIn("MAIN SUBJECT AND SCENE: a sandwich", prompt)
        self.assertIn("NOT add new people", prompt)

    def test_russian_bot_translates_then_renders(self):
        with patch("bot.translate_prompt", return_value="a sandwich") as tr:
            with patch("bot.generate_image", return_value=JPEG) as gen:
                self.bot.process(self.update("бутерброд"))
        tr.assert_called_once()
        self.assertTrue(gen.called)
        call_args, call_kwargs = gen.call_args
        self.assertEqual(call_args[0], "a sandwich")
        self.assertEqual(call_kwargs["model"], "flux2-klein-4b")

    def test_translation_error_refunds_quota(self):
        with patch("bot.translate_prompt", side_effect=CloudflareError("bad", 429)):
            with patch("bot.generate_image") as gen:
                self.bot.process(self.update("бутерброд"))
        gen.assert_not_called()
        self.assertEqual(self.bot.store.counters(25)[0], 0)

    def test_generate_and_limit(self):
        with patch("bot.generate_image", return_value=JPEG) as generate:
            self.bot.process(self.update("Evening sky"))
            self.bot.process(self.update("Another picture"))
            generate.assert_called_once()
        self.assertEqual(self.telegram.images[0][1], JPEG)
        self.assertIn("Лимит", self.telegram.texts[-1][1])
        self.assertEqual(self.bot.store.counters(25)[0], 1)

    def test_error_refunds_quota(self):
        with patch("bot.generate_image", side_effect=CloudflareError("rate limited", 429)):
            self.bot.process(self.update("Forest"))
        self.assertEqual(self.bot.store.counters(25)[0], 0)
        self.assertIn("ограничил запросы", self.telegram.texts[-1][1])

    def test_group_message_ignored(self):
        update = self.update("A picture")
        update["message"]["chat"]["type"] = "supergroup"
        with patch("bot.generate_image") as gen:
            self.bot.process(update)
            gen.assert_not_called()
        self.assertEqual(self.telegram.texts, [])


if __name__ == "__main__":
    unittest.main()
