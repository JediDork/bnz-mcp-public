FROM python:3.12-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CHROMIUM_PATH=/usr/bin/chromium BNZ_DATA_DIR=/data HOME=/tmp
RUN apt-get update && apt-get install -y --no-install-recommends chromium ca-certificates tzdata fonts-liberation && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && groupadd -g 10001 bnz && useradd -u 10001 -g bnz -M bnz && install -d -o bnz -g bnz -m 700 /data
COPY *.py ./
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=4s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).close()"
CMD ["python","service.py"]
