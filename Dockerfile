FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src

RUN pip install --no-cache-dir ".[server]"

EXPOSE 8080

CMD ["sh", "-c", "gunicorn trainer.server:application --bind 0.0.0.0:${PORT} --workers 1 --threads 4 --timeout 120 --limit-request-line 4094"]
