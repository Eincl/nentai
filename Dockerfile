# nentai: personal hitomi.la web viewer. Code only; state and image cache live in the bind-mounted /app/data.
FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY nentai/ nentai/
COPY static/ static/
USER 1001:1001
EXPOSE 8780
ENV NENTAI_DATA=/app/data NENTAI_HOST=0.0.0.0 NENTAI_PORT=8780
CMD ["python", "-m", "nentai.app"]
