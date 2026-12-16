#!/usr/bin/env bash
# Run a command (a backup, a sync, a cleanup) and tell a MeshHound push monitor how it went.
#   success → an "up" ping
#   failure → status=down with the exit code, so the alert says what broke
#   no ping at all (box off, job hung, cron didn't run) → the push monitor goes down when its interval passes
#
# Usage:  PUSH_URL=http://192.168.1.20:8787/api/push/<token> push-after.sh rsync -a /srv/data/ /mnt/backup/data/
# The push URL is on the monitor's page in MeshHound (admins only). It can mark the monitor up, so keep it private.
set -uo pipefail

if [[ $# -eq 0 ]]; then
  echo "usage: PUSH_URL=... $0 command [args...]" >&2
  exit 2
fi
: "${PUSH_URL:?set PUSH_URL to the push URL of the monitor}"
name="${JOB_NAME:-$(basename "$1")}"

ping_meshhound() {
  # --fail: an unknown token (404) counts as an error; --max-time: never hang the job on a dead network
  curl --fail --silent --show-error --max-time 10 --retry 3 --retry-delay 5 --get "$@" "$PUSH_URL" >/dev/null
}

if "$@"; then
  ping_meshhound
else
  code=$?
  ping_meshhound --data-urlencode "status=down" --data-urlencode "msg=$name failed (exit $code)"
  exit "$code"
fi
