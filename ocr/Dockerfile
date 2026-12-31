# nentai-ocr: text detection + recognition sidecar for nentai's translation feature. Internal only.
# Models are downloaded at build time, pinned by revision and sha256 (fetch_models.py).
FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c AS models
COPY fetch_models.py /fetch_models.py
RUN python /fetch_models.py /models

FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    OCR_MODELS=/models OCR_PORT=8790
WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir --no-deps --index-url https://download.pytorch.org/whl/cpu torch==2.15.0 \
 && pip install --no-cache-dir -r requirements.lock
COPY --from=models /models /models
COPY server.py .
USER 1001:1001
EXPOSE 8790
CMD ["python", "server.py"]
