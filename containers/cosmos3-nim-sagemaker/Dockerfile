# NIM-Shim for SageMaker: wraps NVIDIA NIM cosmos3-reasoner container
# to listen on port 8080 (SageMaker's expected port) and handle
# /ping and /invocations via Caddy reverse proxy.
#
# SageMaker expects:
#   GET  /ping         → 200 OK (health check)
#   POST /invocations  → inference response (OpenAI chat completions format)
#
# NIM provides:
#   GET  /v1/health/ready → 200 OK
#   POST /v1/chat/completions → OpenAI-compatible inference
#
# NIM listens on port 8000 (NIM_HTTP_API_PORT).
# Caddy listens on port 8080 and rewrites paths.

ARG NIM_IMAGE=nvcr.io/nim/nvidia/cosmos3-reasoner:1.7.0
FROM ${NIM_IMAGE}

USER root

# Install Caddy (lightweight reverse proxy)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl debian-keyring debian-archive-keyring apt-transport-https \
    && curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg \
    && curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list \
    && apt-get update && apt-get install -y caddy \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Caddy configuration: rewrite SageMaker paths, then proxy to NIM on 8000
RUN cat > /etc/caddy/Caddyfile <<'EOF'
:8080 {
    handle /ping {
        rewrite * /v1/health/ready
        reverse_proxy 127.0.0.1:8000
    }

    handle /invocations {
        rewrite * /v1/chat/completions
        reverse_proxy 127.0.0.1:8000
    }

    handle /v1/* {
        reverse_proxy 127.0.0.1:8000
    }

    handle /* {
        reverse_proxy 127.0.0.1:8000
    }
}
EOF

# Startup helper: read the NGC API key from Secrets Manager with the endpoint's execution
# role, so the key is never part of the SageMaker model definition. boto3 goes into its own
# directory so NIM's Python environment is left untouched.
RUN (python3 -m pip --version >/dev/null 2>&1 || \
        (apt-get update && apt-get install -y --no-install-recommends python3-pip && rm -rf /var/lib/apt/lists/*)) \
    && python3 -m pip install --no-cache-dir --target /opt/shim-deps boto3==1.44.18
RUN cat > /opt/fetch_ngc_key.py <<'PY'
import os
import sys

import boto3

secret_id = os.environ["NGC_API_KEY_SECRET_ID"]
value = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]
sys.stdout.write(value.strip())
PY

# Startup script: launch NIM in background, wait for ready, then start Caddy
RUN cat > /opt/start.sh <<'SCRIPT'
#!/bin/bash
set -e

if [ -z "${NGC_API_KEY:-}" ] && [ -n "${NGC_API_KEY_SECRET_ID:-}" ]; then
    echo "[shim] Reading the NGC API key from Secrets Manager (${NGC_API_KEY_SECRET_ID})..."
    NGC_API_KEY="$(PYTHONPATH=/opt/shim-deps python3 /opt/fetch_ngc_key.py)" \
        || { echo "[shim] ERROR: could not read ${NGC_API_KEY_SECRET_ID}"; exit 1; }
    export NGC_API_KEY
fi

echo "[shim] Starting NVIDIA NIM cosmos3-reasoner (port 8000)..."
/opt/nim/start_server.sh &
NIM_PID=$!

echo "[shim] Waiting for NIM to become ready..."
MAX_WAIT=1200
ELAPSED=0
while [ $ELAPSED -lt $MAX_WAIT ]; do
    if curl -sf http://127.0.0.1:8000/v1/health/ready > /dev/null 2>&1; then
        echo "[shim] NIM is ready after ${ELAPSED}s"
        break
    fi
    sleep 5
    ELAPSED=$((ELAPSED + 5))
    if [ $((ELAPSED % 60)) -eq 0 ]; then
        echo "[shim] Still waiting... (${ELAPSED}s elapsed)"
    fi
done

if [ $ELAPSED -ge $MAX_WAIT ]; then
    echo "[shim] ERROR: NIM did not become ready within ${MAX_WAIT}s"
    exit 1
fi

echo "[shim] Starting Caddy reverse proxy on port 8080..."
exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
SCRIPT
RUN chmod +x /opt/start.sh

EXPOSE 8080

ENTRYPOINT ["/opt/start.sh"]
