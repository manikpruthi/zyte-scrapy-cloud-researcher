ARG CMD_BUILD_PLATFORM=linux/amd64
ARG COMMAND_CODE_VERSION=1.100.1
FROM --platform=linux/amd64 node:22-bookworm-slim AS node
FROM --platform=${CMD_BUILD_PLATFORM} node:22-bookworm-slim AS cmd_install
ARG COMMAND_CODE_VERSION
RUN npm install -g --prefix /opt/cmd --no-audit --no-fund --os=linux --cpu=x64 command-code@${COMMAND_CODE_VERSION} \
    && npm cache clean --force \
    && /opt/cmd/bin/cmd --version \
    && ls -la /opt/cmd/bin/cmd /opt/cmd/lib/node_modules/command-code/dist/index.mjs

FROM --platform=linux/amd64 python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 TERM=xterm SCRAPY_SETTINGS_MODULE=researcher.settings NODE_OPTIONS=--max-old-space-size=512
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git ripgrep && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=cmd_install /opt/cmd/lib/node_modules/command-code /usr/local/lib/node_modules/command-code
RUN ln -s ../lib/node_modules/command-code/dist/index.mjs /usr/local/bin/cmd \
    && ln -s ../lib/node_modules/command-code/dist/index.mjs /usr/local/bin/cmdc \
    && ln -s ../lib/node_modules/command-code/dist/index.mjs /usr/local/bin/command-code \
    && ln -s ../lib/node_modules/command-code/dist/index.mjs /usr/local/bin/commandcode \
    && chmod +x /usr/local/lib/node_modules/command-code/dist/index.mjs \
    && node --version \
    && test -x /usr/local/bin/cmd
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir --default-timeout=180 --retries=5 setuptools wheel
COPY . /app
RUN pip install --no-cache-dir --no-build-isolation --no-deps . && test -x /usr/local/bin/research_worker.py && test -x /usr/local/bin/research_fetch.py
