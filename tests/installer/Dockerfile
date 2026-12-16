# A Debian or Ubuntu image that boots systemd, for testing install.sh the way it runs on a real box.
ARG BASE=debian:12
FROM ${BASE}
ENV container=docker DEBIAN_FRONTEND=noninteractive
# The mirrors are sometimes caught mid-sync ("File has unexpected size", a listed package gone): try three times.
# Debian 11 is past its end of life and its packages are moving to archive.debian.org. If the normal mirrors still
# fail, install from the archive instead.
RUN set -e; PKGS="systemd systemd-sysv dbus ca-certificates curl python3"; \
    ok=; for try in 1 2 3; do \
      if apt-get update -qq && apt-get install -y -qq --no-install-recommends $PKGS >/dev/null; then ok=1; break; fi; \
      echo "apt failed (try $try of 3), waiting for the mirror"; sleep 30; \
    done; \
    if [ -z "$ok" ]; then \
      . /etc/os-release; [ "$VERSION_CODENAME" = bullseye ] || exit 1; \
      echo "Debian 11 is end of life: using archive.debian.org"; \
      rm -f /etc/apt/sources.list.d/*; \
      printf '%s\n' "deb http://archive.debian.org/debian bullseye main" \
        "deb http://archive.debian.org/debian-security bullseye-security main" > /etc/apt/sources.list; \
      apt-get update -qq; \
      apt-get install -y -qq --no-install-recommends $PKGS >/dev/null; \
    fi; \
    rm -rf /var/lib/apt/lists/*
RUN systemctl mask getty.target systemd-logind.service console-getty.service || true
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
