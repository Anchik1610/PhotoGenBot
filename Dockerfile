FROM python:3.12-slim
WORKDIR /app
COPY bot.py cloudflare_ai.py config.py limits.py telegram_api.py ./
ENV PYTHONUNBUFFERED=1
VOLUME ["/app/data"]
CMD ["python", "bot.py"]
