FROM node:26.15.1-slim AS web
WORKDIR /web
COPY package.json package-lock.json ./
COPY scripts ./scripts
RUN npm ci --omit=optional --ignore-scripts && npm run vendor

FROM python:3.15.3-slim
# Tesseract language packs in the image; choose the ones OCR uses at runtime with OCR_LANGS (e.g. nld+eng).
ARG OCR_PACKAGES="eng nld deu fra spa ita"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data OMP_THREAD_LIMIT=1
WORKDIR /srv
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr $(for l in $OCR_PACKAGES; do echo tesseract-ocr-$l; done) \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY --from=web /web/app/static/pdfjs ./app/static/pdfjs
RUN useradd -u 10001 app && mkdir -p /data && chown app /data
USER 10001
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/healthz', timeout=4)"
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips=\"${FORWARDED_ALLOW_IPS:-127.0.0.1}\""]
