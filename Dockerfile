FROM python:3.12-slim

ARG INSTALL_PLAYWRIGHT_BROWSER=0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    XGENT_SOURCE_DIR=/opt/xgent \
    XGENT_RUNTIME_DIR=/data \
    XGENT_WEB_HOST=0.0.0.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/xgent

COPY requirements.txt /opt/xgent/requirements.txt
RUN pip install --upgrade pip && pip install -r /opt/xgent/requirements.txt \
    && if [ "$INSTALL_PLAYWRIGHT_BROWSER" = "1" ]; then \
         playwright install --with-deps chromium; \
       fi

COPY bin /opt/xgent/bin
COPY prompts /opt/xgent/prompts
COPY skill-public /opt/xgent/skill-public
COPY tools /opt/xgent/tools
COPY xgent_app /opt/xgent/xgent_app
COPY xgent_cli.py xgent_conversation.py xgent_server.py xgent_trigger.py LICENSE README.md /opt/xgent/

RUN useradd --create-home --uid 10001 --shell /bin/bash xgent \
    && mkdir -p /data \
    && chown -R xgent:xgent /opt/xgent /data

USER xgent
WORKDIR /data

EXPOSE 8790

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('XGENT_WEB_PORT', '8790'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3)"

ENTRYPOINT ["python", "/opt/xgent/tools/docker_entrypoint.py"]
