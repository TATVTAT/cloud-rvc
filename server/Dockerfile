FROM python:3.12-slim-bookworm

# RVC 官方仓库的固定版本
ARG RVC_COMMIT=18fe9fc8e8
# 基础模型下载地址，国内可用 https://hf-mirror.com
ARG HF_ENDPOINT=https://huggingface.co
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates libgomp1 \
 && rm -rf /var/lib/apt/lists/*

RUN pip install torch==2.7.1+cu128 torchaudio==2.7.1+cu128 \
      --index-url https://download.pytorch.org/whl/cu128 --extra-index-url https://pypi.org/simple

COPY docker/requirements.txt /tmp/
RUN pip install -r /tmp/requirements.txt

RUN mkdir -p /opt/rvc \
 && curl -fsSL "https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/archive/${RVC_COMMIT}.tar.gz" \
    | tar -xz --strip-components=1 -C /opt/rvc \
 && rm -rf /opt/rvc/assets/hubert_base /opt/rvc/assets/astraf0.pt
COPY docker/base_models.py /tmp/
RUN HF_ENDPOINT="$HF_ENDPOINT" python /tmp/base_models.py /opt/rvc/assets

COPY pyproject.toml /app/
COPY cloud_rvc /app/cloud_rvc
RUN pip install --no-deps /app
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && useradd -u 1000 -m rvc \
 && printf '#!/bin/sh\nexec /entrypoint.sh password "$@"\n' > /usr/local/bin/password && chmod +x /usr/local/bin/password

ENV CLOUD_RVC_DATA=/data CLOUD_RVC_MODELS=/models NUMBA_CACHE_DIR=/tmp/numba
EXPOSE 8443
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s --start-period=1m \
  CMD curl -fsk https://127.0.0.1:8443/healthz || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
