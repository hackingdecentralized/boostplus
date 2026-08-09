# syntax=docker/dockerfile:1.7
# =============================================================================
#  Workload generator, mev_sendBundle adapter and experiment recorder.
#  One small image, three entrypoints (chosen by the compose `command:`).
# =============================================================================
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}

LABEL org.opencontainers.image.title="boostplus-devnet/workload" \
      org.opencontainers.image.description="Deterministic local order-flow generator and experiment recorder. Test keys only."

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY common.py   /app/common.py
COPY txgen.py    /app/txgen.py
COPY send.py     /app/send.py
COPY mev_shim.py /app/mev_shim.py
COPY recorder.py /app/recorder.py
COPY mempool_parquet.py /app/mempool_parquet.py

CMD ["python", "-u", "/app/txgen.py"]
