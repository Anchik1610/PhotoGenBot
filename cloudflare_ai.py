"""Cloudflare Workers AI: translation RU→EN and image generation; stdlib only."""
from __future__ import annotations

import base64
import binascii
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid

IMAGE_MODELS = {
    "flux2-klein-4b": "@cf/black-forest-labs/flux-2-klein-4b",
    "flux1-schnell": "@cf/black-forest-labs/flux-1-schnell",
}
TRANSLATION_MODEL = "@cf/meta/m2m100-1.2b"
MAX_RESPONSE_BYTES = 20 * 1024 * 1024


class CloudflareError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def image_format(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    raise CloudflareError("Cloudflare вернул данные неизвестного формата изображения")


def _post(account_id: str, api_token: str, model_id: str,
          body: bytes, content_type: str) -> tuple[bytes, str]:
    if not account_id or not account_id.strip():
        raise ValueError("Не задан CLOUDFLARE_ACCOUNT_ID")
    if not api_token or not api_token.strip():
        raise ValueError("Не задан CLOUDFLARE_API_TOKEN")

    account = urllib.parse.quote(account_id.strip(), safe="")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model_id}"
    request = urllib.request.Request(
        url,
        method="POST",
        data=body,
        headers={
            "Authorization": f"Bearer {api_token.strip()}",
            "Content-Type": content_type,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            response_body = response.read(MAX_RESPONSE_BYTES + 1)
            response_type = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        raise CloudflareError(f"Cloudflare HTTP {error.code}", error.code) from None
    except (urllib.error.URLError, TimeoutError):
        raise CloudflareError("Не удалось связаться с Cloudflare") from None

    if len(response_body) > MAX_RESPONSE_BYTES:
        raise CloudflareError("Слишком большой ответ Cloudflare")
    return response_body, response_type


def _json_result(body: bytes) -> dict:
    try:
        parsed = json.loads(body)
        if not isinstance(parsed, dict) or parsed.get("success") is False:
            raise ValueError("API сообщил об ошибке")
        result = parsed.get("result", parsed)
        if not isinstance(result, dict):
            raise ValueError("Неверный формат result")
        return result
    except (UnicodeDecodeError, ValueError, TypeError):
        raise CloudflareError("Некорректный JSON в ответе Cloudflare") from None


def translate_prompt(text: str, account_id: str, api_token: str) -> str:
    """Переводит русский текст на английский в Cloudflare (отдельный API-запрос)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Пустое описание для перевода")
    payload = {
        "text": text.strip(),
        "source_lang": "ru",
        "target_lang": "en",
    }
    body, _ = _post(
        account_id, api_token, TRANSLATION_MODEL,
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        "application/json",
    )
    result = _json_result(body)
    translated = result.get("translated_text")
    if not isinstance(translated, str) or not translated.strip():
        raise CloudflareError("Переводчик Cloudflare не вернул английский текст")
    return translated.strip()


def _multipart(fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----CloudflareArtBot" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append((
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f'{value}\r\n'
        ).encode("utf-8"))
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def generate_image(
    prompt: str,
    account_id: str,
    api_token: str,
    steps: int = 4,
    *,
    model: str = "flux2-klein-4b",
    width: int = 768,
    height: int = 768,
) -> bytes:
    """Генерирует и возвращает байты JPEG/PNG; расходует квоту Cloudflare.

    flux2-klein-4b: multipart, 4 шага фиксированы (steps игнорируется).
    flux1-schnell: JSON API, steps=1..8.
    """
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 2048:
        raise ValueError("Описание должно содержать от 1 до 2048 символов")
    if model not in IMAGE_MODELS:
        raise ValueError("Неизвестная модель: " + str(model))
    if type(steps) is not int or not 1 <= steps <= 8:
        raise ValueError("steps должен быть целым числом от 1 до 8")
    if type(width) is not int or not 256 <= width <= 1920:
        raise ValueError("Ширина должна быть 256..1920")
    if type(height) is not int or not 256 <= height <= 1920:
        raise ValueError("Высота должна быть 256..1920")

    if model == "flux2-klein-4b":
        payload, content_type = _multipart({
            "prompt": prompt.strip(),
            "width": str(width),
            "height": str(height),
        })
    else:
        payload = json.dumps({"prompt": prompt.strip(), "steps": steps}).encode("utf-8")
        content_type = "application/json"

    body, response_type = _post(
        account_id, api_token, IMAGE_MODELS[model], payload, content_type
    )
    if response_type.lower().startswith("image/"):
        image = body
    else:
        result = _json_result(body)
        try:
            image = base64.b64decode(result["image"], validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise CloudflareError("Не удалось декодировать картинку из Cloudflare") from None
    image_format(image)
    return image
