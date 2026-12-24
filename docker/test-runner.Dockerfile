# syntax=docker/dockerfile:1
FROM node:24.24.0-bookworm-slim AS node-runtime
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        curl \
        git \
        libatomic1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && test "$(node --version)" = v24.24.0

WORKDIR /workspace

COPY requirements.txt ./
COPY config/requirements_server.txt config/requirements_server.txt
COPY config/requirements_relay.txt config/requirements_relay.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -r config/requirements_server.txt \
    && pip install --no-cache-dir -r config/requirements_relay.txt

COPY package.json package-lock.json ./
RUN npm ci --omit=optional \
    && npx playwright install --with-deps chromium

COPY . .

CMD ["./run_all_tests.sh"]
