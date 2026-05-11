FROM rust:1-slim AS rust-builder
WORKDIR /build
COPY worker/ ./
RUN cargo build --release

FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends libsodium-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py grinder.py ./
COPY --from=rust-builder /build/target/release/solscri-worker ./

CMD ["python", "bot.py"]
