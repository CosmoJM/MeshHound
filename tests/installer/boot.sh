#!/usr/bin/env bash
# Build the systemd test image for a base image and platform, start it as container "box" with the repo at /src,
# and wait until systemd has finished booting.
#
#   tests/installer/boot.sh debian:12 linux/amd64
set -euo pipefail

BASE="${1:?base image, e.g. debian:12}"
PLATFORM="${2:-linux/amd64}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"

docker build -q --platform "$PLATFORM" --build-arg "BASE=$BASE" -t meshhound-systemd "$HERE"
docker run -d --name box --platform "$PLATFORM" --privileged --cgroupns=host \
  -v /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock \
  -v "$ROOT:/src:ro" meshhound-systemd >/dev/null

for _ in $(seq 120); do
  state=$(docker exec box systemctl is-system-running 2>/dev/null || true)
  case "$state" in
    running|degraded) echo "systemd is $state"; exit 0 ;;
  esac
  sleep 2
done
echo "systemd didn't finish booting (last state: ${state:-none})" >&2
docker logs box >&2 || true
exit 1
