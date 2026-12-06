FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY cloud_server.py safe_http.py local_business_discovery.py citation_discovery.py citation_audit.py _stream_add.py .
COPY dashboard.html dashboard.js ./
COPY assets ./assets
ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "uvicorn cloud_server:app --host 0.0.0.0 --port ${PORT}"]
