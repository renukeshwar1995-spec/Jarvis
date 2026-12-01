# Jarvis Gateway container. Build from the repository root:
#   docker build -f gateway/Dockerfile -t jarvis-gateway .
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 GATEWAY_DB_PATH=/data/usage.db
WORKDIR /app
COPY gateway/requirements.txt gateway/requirements.txt
RUN pip install --no-cache-dir -r gateway/requirements.txt
COPY gateway/ gateway/
RUN useradd --create-home jarvis && mkdir -p /data && chown jarvis /data
USER jarvis
EXPOSE 8080
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
