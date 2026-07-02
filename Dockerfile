FROM python:3.12-slim

# Build tooling for native wheels that occasionally need compiling.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY . .

RUN pip install --no-cache-dir . nautilus_trader

# Persist backtest caches / sqlite DB / brain storage outside the container.
ENV HARNESS_DATA_DIR=/data
VOLUME ["/data"]

EXPOSE 8000 8010

# Default service: the HTTP API. docker-compose overrides for the MCP service.
CMD ["harness-api"]
