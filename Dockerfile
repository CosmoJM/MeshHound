# MeshHound container image (multi-arch: amd64, arm64, armv7)
# Stage 1 builds wheels (some dependencies have no prebuilt armv7 wheels and need a compiler).
FROM python:3.12-slim AS build
ARG PIP_NO_BINARY=""
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential libffi-dev pkg-config libudev-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml README.md LICENSE constraints.txt ./
COPY meshhound ./meshhound
# constraints.txt pins every library to the tested versions (scripts/update-constraints.sh regenerates it)
RUN pip wheel --no-cache-dir -c constraints.txt -w /wheels ".[bumble]" \
 && cp constraints.txt /wheels/

FROM python:3.12-slim
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends iputils-ping libcap2-bin libusb-1.0-0 tzdata \
 && setcap cap_net_raw+ep /usr/bin/ping \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links /wheels -c /wheels/constraints.txt "meshhound[bumble]" \
 && rm -rf /wheels \
 && useradd --system --home /data --shell /usr/sbin/nologin meshhound \
 && mkdir -p /data && chown meshhound /data

ENV MESHHOUND_DATA=/data MESHHOUND_PORT=8787 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8787
USER meshhound
HEALTHCHECK --interval=60s --timeout=5s CMD ["meshhound", "healthcheck"]
ENTRYPOINT ["meshhound"]
CMD ["serve"]
