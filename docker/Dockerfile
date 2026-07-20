FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 LOG_JSON=1

COPY pyproject.toml README.md ./
COPY src ./src
COPY config ./config
RUN pip install --no-cache-dir .

# Non-root; the app only needs to write the SQLite DB and KILL file in /data
RUN useradd -m trader && mkdir /data && chown trader /data
USER trader
WORKDIR /data
ENV DATABASE_URL=sqlite:////data/drifttrader.db

ENTRYPOINT ["drifttrader"]
CMD ["--help"]
