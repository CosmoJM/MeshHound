# MeshHound container image (multi-arch: amd64, arm64, armv7)
# Stage 1 builds wheels (some dependencies have no prebuilt armv7 wheels and need a compiler).
FROM python:3.12-slim AS build
ARG PIP_NO_BINARY=""
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libffi-dev pkg-config libudev-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY meshhound ./meshhound
RUN pip wheel --no-cache-dir -w /wheels ".[bumble]"

FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends iputils-ping libcap2-bin libusb-1.0-0 \
 && setcap cap_net_raw+ep /usr/bin/ping \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links /wheels "meshhound[bumble]" \
 && rm -rf /wheels \
 && useradd --system --home /data --shell /usr/sbin/nologin meshhound \
 && mkdir -p /data && chown meshhound /data

ENV MESHHOUND_DATA=/data MESHHOUND_PORT=8787 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8787
USER meshhound
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"MESHHOUND_PORT\"]}/healthz',timeout=4)"
ENTRYPOINT ["meshhound"]
CMD ["serve"]
