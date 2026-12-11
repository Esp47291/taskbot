FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY bot ./bot
COPY webapp ./webapp

RUN useradd --create-home appuser && mkdir -p /app/data/attachments && chown -R appuser /app/data
USER appuser

CMD ["python", "-m", "bot.main"]
