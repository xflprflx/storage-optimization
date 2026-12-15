# Slotta em contêiner: um único processo uvicorn (o desfazer do mapa, as rodadas do "Aplicar" e os jobs ficam na
# memória do processo — não use --workers > 1 nem várias réplicas). Banco: PostgreSQL via SLOTTA_DB_URL
# (docker-compose.yml) ou, sem ela, SQLite em /app/data (monte um volume).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SLOTTA_DB_URL=sqlite:////app/data/slotta.db

# fonte CJK para os PDFs em chinês
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN useradd --create-home --uid 1000 slotta \
    && mkdir -p /app/data /app/uploads \
    && chown -R slotta:slotta /app
USER slotta

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/login', timeout=4)" || exit 1

# --proxy-headers: atrás do proxy reverso (Nginx/Traefik), o app enxerga o https (cookie de login "secure")
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", \
     "--timeout-keep-alive", "75"]
