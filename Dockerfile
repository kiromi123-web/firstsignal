FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FS_CONFIG=/app/firstsignal.yaml \
    FS_DB=/app/data/firstsignal.db \
    FS_INTERVAL=3600

WORKDIR /app

COPY pyproject.toml LICENSE ./
COPY src ./src
COPY lenses ./lenses
COPY firstsignal.example.yaml ./
# Self-contained default config so the image runs with zero bind mounts (mount your own over it to customize).
COPY firstsignal.example.yaml ./firstsignal.yaml
# Editable install keeps lenses/ resolvable next to the package source.
RUN pip install --no-cache-dir -e '.[chat]' \
    && useradd --create-home --uid 1000 firstsignal \
    && mkdir -p /app/data && chown -R firstsignal /app/data

USER firstsignal
VOLUME ["/app/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz')" || exit 1

# Web UI + API; the pipeline runs every FS_INTERVAL seconds (and on demand via 立即扫描).
# One-shot CLI still works: docker run firstsignal run --since 48h
ENTRYPOINT ["firstsignal"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000"]
