#!/bin/sh
# Starts MeshHound in the Home Assistant add-on. Its data lives in /data, the add-on's persistent folder;
# the Supervisor writes the add-on options to /data/options.json and sets TZ to Home Assistant's time zone.
set -eu

LEVEL=$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("log_level", "info"))' 2>/dev/null || echo info)
case "$LEVEL" in debug|info|warning|error) ;; *) LEVEL=info ;; esac

export MESHHOUND_DATA=/data MESHHOUND_PORT=8787 MESHHOUND_LOG="$LEVEL"
exec meshhound serve
