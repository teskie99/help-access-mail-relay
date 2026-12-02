FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000 \
    DATA_DIR=/data

# OCR for scanned attachments: Tesseract reads the text, Poppler turns PDF pages into pictures.
# Add more languages with e.g. tesseract-ocr-fra, then set OCR_LANGS=eng+fra.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng poppler-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Run as an unprivileged user. Staged files live in /data and are temporary by design.
RUN useradd --system --uid 10001 relay && mkdir -p /data && chown relay /data
USER relay

EXPOSE 8000
CMD ["python", "-m", "app.server"]
