FROM golang:1.26-bookworm AS bybit-client
WORKDIR /src
COPY bybit-client/ ./
ENV CGO_ENABLED=0 GOPROXY=off GOTOOLCHAIN=local
RUN go test -mod=vendor ./... && \
    go build -mod=vendor -trimpath -ldflags="-s -w" -o /out/bybit-funding . && \
    find vendor -name LICENSE -exec cat {} \; > /out/LICENSES

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data
WORKDIR /app
# libgomp1: OpenMP runtime required by LightGBM (Omni-Quant self-learning models)
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=bybit-client /out/bybit-funding /usr/local/bin/bybit-funding
COPY --from=bybit-client /out/LICENSES /usr/local/share/doc/bybit-funding/LICENSES
COPY tradebot ./tradebot
COPY omniquant ./omniquant
RUN mkdir -p /app/data
# Railway монтирует volume от root, поэтому процесс работает от root внутри контейнера.
CMD ["python", "-m", "tradebot"]
