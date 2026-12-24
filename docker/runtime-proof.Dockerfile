# syntax=docker/dockerfile:1

FROM node:22-trixie-slim@sha256:45721e27b64d8e502e2f73c1662ecc4ec1e21da6c750402cbff7b508b4e42298

ARG CODEX_VERSION=0.161.0
ARG CLAUDE_CODE_VERSION=2.1.296

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        ca-certificates \
        git \
        make \
        patch \
        python3 \
        python3-coverage \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -c 'import sys; sys.version_info[:2] == (3, 13) or sys.exit(sys.version)'

RUN npm install --global --omit=dev \
        "@openai/codex@${CODEX_VERSION}" \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

RUN codex_native="$(find \
        /usr/local/lib/node_modules/@openai/codex/node_modules \
        -type f -path '*/vendor/*/bin/codex' -print -quit)" \
    && test -n "${codex_native}" \
    && ln -s "${codex_native}" /usr/local/bin/apply_patch

WORKDIR /opt/magic-glass-box-source
COPY pyproject.toml README.md ./
COPY src ./src
COPY schemas ./schemas
RUN python3 -m venv /opt/magic-glass-box \
    && /opt/magic-glass-box/bin/pip install --no-cache-dir --no-deps . \
    && ln -s /opt/magic-glass-box/bin/magic-glass-box-worker \
        /usr/local/bin/magic-glass-box-worker \
    && rm -rf /opt/magic-glass-box-source

LABEL io.magicglassbox.runtime-proof.codex-version="${CODEX_VERSION}" \
      io.magicglassbox.runtime-proof.claude-code-version="${CLAUDE_CODE_VERSION}"

WORKDIR /workspace
