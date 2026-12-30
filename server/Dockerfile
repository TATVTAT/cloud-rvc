FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates libgomp1 \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt fetch.py /tmp/
RUN pip install -r /tmp/requirements.txt --extra-index-url https://download.pytorch.org/whl/cu128
RUN python /tmp/fetch.py rvc /opt/rvc

COPY pyproject.toml /app/
COPY cloud_rvc /app/cloud_rvc
RUN pip install --no-deps /app
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && useradd -u 1000 -m rvc \
 && printf '#!/bin/sh\nexec /entrypoint.sh password "$@"\n' > /usr/local/bin/password && chmod +x /usr/local/bin/password

ENV CLOUD_RVC_DATA=/data CLOUD_RVC_MODELS=/models NUMBA_CACHE_DIR=/tmp/numba
EXPOSE 8443/tcp 8443/udp
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s --start-period=1m \
  CMD curl -fsk https://127.0.0.1:8443/healthz || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
