FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src
WORKDIR /app

# Exact versions, each checked against a recorded hash.
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY src ./src
RUN printf '#!/bin/sh\nexec python -m calsync.cli "$@"\n' > /usr/local/bin/calsync \
    && chmod 755 /usr/local/bin/calsync

USER 1000:1000
ENTRYPOINT ["calsync"]
