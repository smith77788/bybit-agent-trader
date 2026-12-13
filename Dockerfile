FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tradebot ./tradebot
RUN mkdir -p /app/data
# Railway монтирует volume от root, поэтому процесс работает от root внутри контейнера.
CMD ["python", "-m", "tradebot"]
