# syntax=docker/dockerfile:1
FROM python:3.13-slim

# Keep the package manager version explicit and resolve runtime dependencies
# from the committed lock file.
COPY --from=ghcr.io/astral-sh/uv:0.12.0 /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY red_transporte_mcp/ ./red_transporte_mcp/

RUN uv sync --locked --no-dev \
    && apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system app \
    && useradd --system --gid app --home /app app \
    && mkdir -p /data \
    && chown -R app:app /app /data

USER app
ENV PYTHONUNBUFFERED=1 \
    RED_TRANSPORTE_DATA_DIR=/data

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import os,urllib.parse,urllib.request; prefix='/'.join(p for p in urllib.parse.urlparse(os.getenv('RED_TRANSPORTE_MCP_BASE_URL','')).path.split('/') if p); path=f'/{prefix}/health' if prefix else '/health'; urllib.request.urlopen(f'http://127.0.0.1:8001{path}')"

ENTRYPOINT ["/app/.venv/bin/red-transporte-mcp", "--transport", "http", "--host", "0.0.0.0", "--port", "8001"]
