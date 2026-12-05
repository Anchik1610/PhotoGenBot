"""Опциональный платный/квотируемый тест реального API (требует --confirm)."""
from __future__ import annotations

import argparse
from pathlib import Path

from cloudflare_ai import generate_image, image_format, translate_prompt
from config import Config


def main():
    parser = argparse.ArgumentParser(description="Один настоящий запрос Cloudflare Workers AI")
    parser.add_argument("--prompt", default="A cozy house near a lake at sunrise, watercolor illustration")
    parser.add_argument("--confirm", action="store_true", help="Подтверждение расходования лимита Cloudflare")
    args = parser.parse_args()
    if not args.confirm:
        parser.exit(2, "Для настоящего запроса добавь --confirm. Он расходует квоту Cloudflare.\n")
    cfg = Config.from_env()
    prompt = args.prompt
    if cfg.translate_ru:
        from bot import needs_translation, make_prompt
        if needs_translation(prompt):
            prompt = translate_prompt(prompt, cfg.cloudflare_account_id, cfg.cloudflare_api_token)
    raw = generate_image(prompt, cfg.cloudflare_account_id,
                         cfg.cloudflare_api_token, cfg.steps,
                         model=cfg.image_model,
                         width=cfg.image_width,
                         height=cfg.image_height)
    output = Path(__file__).resolve().parent / ("generated." + image_format(raw))
    output.write_bytes(raw)
    print(f"Картинка сохранена: {output.name} ({len(raw)} байт)")


if __name__ == "__main__":
    main()
