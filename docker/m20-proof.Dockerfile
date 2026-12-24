FROM python:3.13-bookworm@sha256:13fd93ea124518ab0c504b2eabd13e11d22706a958c82c0091b0399f22c2f82f
ENV PYTHONDONTWRITEBYTECODE=1
COPY src/magic_glass_box /usr/local/lib/python3.13/site-packages/magic_glass_box
COPY scripts/m20_proof_worker.py /opt/mgb/worker.py
RUN printf '%s\n' '#!/bin/sh' 'exec python3 -B -I -m magic_glass_box.worker_transport "$@"' \
    > /usr/local/bin/magic-glass-box-worker \
    && chmod 755 /usr/local/bin/magic-glass-box-worker
WORKDIR /workspace
