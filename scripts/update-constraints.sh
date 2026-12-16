#!/usr/bin/env bash
# Regenerate constraints.txt: exact versions of every runtime dependency (default + the bumble extra) and their
# sub-dependencies, resolved once for every platform and every Python from 3.11 up. install.sh and the Dockerfile
# install with it, so two installs of the same release get the same libraries.
#
#   scripts/update-constraints.sh            # keep current pins where they still fit pyproject.toml
#   scripts/update-constraints.sh --upgrade  # move everything to the newest allowed versions
#
# Needs uv (https://github.com/astral-sh/uv). Afterwards run the tests on 3.11 and 3.14 with the new pins.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
command -v uv >/dev/null || { echo "uv is needed: https://github.com/astral-sh/uv" >&2; exit 1; }

UPGRADE=()
case "${1:-}" in
  "") ;;
  --upgrade) UPGRADE=(--upgrade) ;;
  *) echo "usage: $0 [--upgrade]" >&2; exit 2 ;;
esac

# A limit pyproject.toml can't express. libusb-package has no armv7 wheels, and only 1.0.26.1 ships a source
# archive that builds there; bumble pins libusb-package exactly, so armv7 gets the newest bumble that wants
# 1.0.26.1 (0.0.230, which also pulls in aiohttp and grpcio). 1.0.26.1 has no wheels for Python 3.12+, so other
# machines keep the newest bumble and its prebuilt libusb-package. Lift both armv7 lines together once a newer
# libusb-package builds on armv7.
ARMV7="platform_machine == 'armv7l'"
HOLD="$(mktemp)"
trap 'rm -f "$HOLD"' EXIT
printf '%s\n' "libusb-package==1.0.26.1 ; $ARMV7" "bumble<=0.0.230 ; $ARMV7" "bumble>0.0.230 ; platform_machine != 'armv7l'" >"$HOLD"

uv pip compile pyproject.toml --extra bumble \
  --universal --python-version 3.11 -c "$HOLD" \
  --no-annotate --quiet "${UPGRADE[@]}" \
  --custom-compile-command "scripts/update-constraints.sh" \
  -o constraints.txt

# say what the file is for, under uv's own header
sed -i '2a\
# Exact versions for install.sh and the Dockerfile (pip/uv "-c constraints.txt"), checked against\
# pyproject.toml by tests/test_constraints.py. bumble and libusb-package are older on armv7 (see the script).' \
  constraints.txt
echo "constraints.txt updated: $(grep -c '==' constraints.txt) pins"
