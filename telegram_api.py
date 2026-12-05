"""Небольшой клиент официального Telegram Bot API через urllib."""
from __future__ import annotations

import json
import uuid
import urllib.error
import urllib.request

from cloudflare_ai import image_format


class TelegramError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class TelegramClient:
    def __init__(self, token: str):
        if not token:
            raise ValueError("Пустой Telegram token")
        self._root = f"https://api.telegram.org/bot{token}/"

    def _request(self, method: str, body: bytes, content_type: str, timeout: int = 40):
        # Никогда не выводим URL с секретным Telegram token в исключениях.
        request = urllib.request.Request(
            self._root + method,
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise TelegramError(f"Telegram HTTP {exc.code}", exc.code) from None
        except (urllib.error.URLError, TimeoutError):
            raise TelegramError("Telegram сейчас недоступен") from None
        except (ValueError, UnicodeDecodeError):
            raise TelegramError("Telegram вернул некорректный ответ") from None
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise TelegramError("Telegram отклонил API-запрос")
        return result.get("result")

    def call(self, method: str, payload: dict | None = None, timeout: int = 40):
        return self._request(method, json.dumps(payload or {}).encode("utf-8"), "application/json", timeout)

    def send_text(self, chat_id: int, text: str, reply_markup: dict | None = None):
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def send_photo(self, chat_id: int, image: bytes, caption: str = "",
                   reply_markup: dict | None = None):
        extension = image_format(image)
        content_type = "image/png" if extension == "png" else "image/jpeg"
        boundary = "----ImageBot" + uuid.uuid4().hex
        fields = {"chat_id": str(chat_id), "caption": caption[:1024]}
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        parts = []
        for name, value in fields.items():
            parts.append((
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                f"{value}\r\n"
            ).encode("utf-8"))
        parts.append((
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
            f"filename=\"generated.{extension}\"\r\n"
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8"))
        parts.extend((image, f"\r\n--{boundary}--\r\n".encode("ascii")))
        return self._request(
            "sendPhoto", b"".join(parts), f"multipart/form-data; boundary={boundary}", timeout=60
        )

    def get_updates(self, offset: int | None, timeout: int = 25) -> list:
        payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 15)
