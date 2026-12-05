FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run.py .
COPY scripts ./scripts

ENV SCAN_DB_PATH=/data/scan.db
RUN mkdir -p /data

EXPOSE 8000

CMD ["python", "run.py"]
