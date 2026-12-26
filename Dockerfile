# Standalone image (docker compose up). The Home Assistant add-on image is bbq_cook/Dockerfile.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Australia/Adelaide BBQ_DATA=/data
WORKDIR /app
COPY bbq_cook/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY bbq_cook/bbq ./bbq
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz').status==200 else 1)"
CMD ["python", "-m", "bbq", "--host", "0.0.0.0", "--port", "8765", "--data", "/data"]
