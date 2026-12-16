FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system app && useradd --system --gid app --create-home app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x docker/entrypoint.sh && mkdir -p /app/data && chown -R app:app /app

USER app
EXPOSE 8000

ENTRYPOINT ["sh", "docker/entrypoint.sh"]
CMD ["web"]
