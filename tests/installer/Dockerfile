# A Debian or Ubuntu image that boots systemd, for testing install.sh the way it runs on a real box.
ARG BASE=debian:12
FROM ${BASE}
ENV container=docker DEBIAN_FRONTEND=noninteractive
# Debian 11 is past its end of life; once its packages move to archive.debian.org, point apt there
RUN if ! apt-get update -qq; then \
      . /etc/os-release; [ "$VERSION_CODENAME" = bullseye ] || exit 1; \
      echo "Debian 11 is end of life: using archive.debian.org"; \
      rm -f /etc/apt/sources.list.d/*; \
      echo "deb http://archive.debian.org/debian bullseye main" > /etc/apt/sources.list; \
      apt-get update -qq; \
    fi
RUN apt-get install -y -qq --no-install-recommends systemd systemd-sysv dbus ca-certificates curl python3 >/dev/null \
 && rm -rf /var/lib/apt/lists/*
RUN systemctl mask getty.target systemd-logind.service console-getty.service || true
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
