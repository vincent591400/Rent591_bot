FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY telegram_bot.py scraper_591.py ./

CMD ["python", "telegram_bot.py"]
