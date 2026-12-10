# syntax=docker/dockerfile:1.7
# Production control-plane image for `krim serve` (non-root, multi-stage).

FROM python:3.12-slim AS builder
WORKDIR /build
RUN pip install --no-cache-dir uv
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv build --wheel --out-dir /dist

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    KRIM_AGENT_DATABASE=/var/lib/krim/krim.sqlite
WORKDIR /app
RUN groupadd --gid 10001 krim && useradd --uid 10001 --gid 10001 --create-home krim \
    && mkdir -p /var/lib/krim && chown krim:krim /var/lib/krim
COPY --from=builder /dist/*.whl /tmp/
RUN pip install --no-cache-dir "/tmp/$(basename /tmp/*.whl)[personal-mcp]" \
    && rm -rf /tmp/*.whl
USER krim
VOLUME ["/var/lib/krim"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
ENTRYPOINT ["krim"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000"]
