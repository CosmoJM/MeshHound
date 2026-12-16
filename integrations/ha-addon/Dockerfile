# MeshHound as a Home Assistant add-on: the released image plus a start script that keeps the data in /data.
# The Supervisor passes BUILD_FROM from build.yaml; the default here is for a plain `docker build`.
ARG BUILD_FROM=ghcr.io/cosmojm/meshhound:0.1.1
FROM ${BUILD_FROM}

# The Supervisor owns /data and maps the serial ports as root, so the add-on runs as root inside its container.
USER root
COPY run.sh /run.sh
RUN chmod 0755 /run.sh

ENTRYPOINT []
CMD ["/run.sh"]
