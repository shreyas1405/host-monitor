FROM python:3.12-slim AS build
COPY requirements.txt .
RUN python -m venv /venv \
    && /venv/bin/pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt

FROM python:3.12-slim
ENV PATH=/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ENV=production \
    MONITOR_HOST=0.0.0.0
WORKDIR /app
COPY --from=build /venv /venv
COPY monitor.py storage.py alerts.py metrics.py targets.yaml ./
# New named volumes copy this ownership, so the non-root user can write to them.
RUN mkdir data logs && chown 10001:10001 data logs
USER 10001:10001
EXPOSE 5055
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5055/health', timeout=4)"]
# Needs MONITOR_USER and MONITOR_PASSWORD at run time; the container exits without them.
CMD ["python", "monitor.py", "--serve"]
