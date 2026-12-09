FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/tmp DATA_DIR=/data INVOICES_DIR=/data/invoices INVOICE_CONFIG=/app/config.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY generate_invoices.py config.json ./
COPY assets ./assets
COPY dashboard ./dashboard

RUN mkdir -p /data && chmod 777 /data
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"

# One worker so the monthly schedule runs once; threads for concurrent page loads.
CMD ["gunicorn", "-w", "1", "--threads", "4", "-t", "180", "-b", "0.0.0.0:8080", "dashboard.app:app"]
