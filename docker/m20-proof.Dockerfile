FROM python:3.12@sha256:9dd21fafb95870b99f9faa703a947d08feeb673048ad556e92ce503d0c086a95
ENV PYTHONDONTWRITEBYTECODE=1
COPY src/magic_glass_box /usr/local/lib/python3.12/site-packages/magic_glass_box
COPY scripts/m20_proof_worker.py /opt/mgb/worker.py
RUN printf '%s\n' '#!/bin/sh' 'exec python3 -B -I -m magic_glass_box.worker_transport "$@"' \
    > /usr/local/bin/magic-glass-box-worker \
    && chmod 755 /usr/local/bin/magic-glass-box-worker
WORKDIR /workspace
