FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-liberation \
    fonts-dejavu-core \
    curl \
    unzip \
    ca-certificates \
    && curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 user
WORKDIR /app

COPY clipper/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install --with-deps chromium && chmod -R 755 /ms-playwright

COPY --chown=user:user clipper/ .
RUN mkdir -p downloads clips cache temp && chown -R user:user /app

USER user

ENV PORT=10000
ENV HOST=0.0.0.0
EXPOSE 10000

CMD ["python", "app.py"]
