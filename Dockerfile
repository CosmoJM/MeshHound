# MeshHound container image (multi-arch: amd64, arm64, armv7)
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends iputils-ping libcap2-bin libusb-1.0-0 \
 && setcap cap_net_raw+ep /usr/bin/ping \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY meshhound ./meshhound
RUN pip install --no-cache-dir ".[bumble]" \
 && useradd --system --home /data --shell /usr/sbin/nologin meshhound \
 && mkdir -p /data && chown meshhound /data

ENV MESHHOUND_DATA=/data MESHHOUND_PORT=8787 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8787
USER meshhound
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"MESHHOUND_PORT\"]}/healthz',timeout=4)"
ENTRYPOINT ["meshhound"]
CMD ["serve"]
