#!/usr/bin/env bash
# Keep the translations of the web pages in step with the code (T-317).
#
#   scripts/update-translations.sh          # extract the strings, update every language, compile them
#   scripts/update-translations.sh new de   # start a new language (here German), then update as above
#
# Steps: the strings in the Python code and the page templates (see babel.cfg) go into
# meshhound/locale/meshhound.pot; each meshhound/locale/<lang>/LC_MESSAGES/meshhound.po gets the new and changed
# strings (new ones empty, changed ones marked fuzzy); each .po is compiled into the meshhound.mo that MeshHound
# reads. Commit the .pot, the .po and the .mo files: installs and the Docker image use the .mo as they are, without
# Babel. Needs Babel, which the dev extra installs: pip install -e '.[dev]'.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYBABEL="${PYBABEL:-pybabel}"
command -v "$PYBABEL" >/dev/null || PYBABEL="$ROOT/.venv/bin/pybabel"
[ -x "$PYBABEL" ] || command -v "$PYBABEL" >/dev/null || { echo "pybabel is needed: pip install -e '.[dev]'" >&2; exit 1; }

LOCALE=meshhound/locale
POT="$LOCALE/meshhound.pot"

"$PYBABEL" extract -F babel.cfg -k N_ --no-wrap --sort-output --add-location=file --omit-header \
  --project=MeshHound -o "$POT" meshhound

case "${1:-}" in
  "") ;;
  new)
    lang="${2:?usage: $0 new <language code, e.g. de or pt_BR>}"
    [ -e "$LOCALE/$lang/LC_MESSAGES/meshhound.po" ] && { echo "$lang exists already" >&2; exit 1; }
    "$PYBABEL" init -D meshhound -i "$POT" -d "$LOCALE" -l "$lang" --no-wrap
    ;;
  *) echo "usage: $0 [new <lang>]" >&2; exit 2 ;;
esac

for po in "$LOCALE"/*/LC_MESSAGES/meshhound.po; do
  [ -e "$po" ] || continue  # English only so far
  lang="$(basename "$(dirname "$(dirname "$po")")")"
  "$PYBABEL" update -D meshhound -i "$POT" -d "$LOCALE" -l "$lang" --no-wrap --ignore-obsolete
  "$PYBABEL" compile -D meshhound -d "$LOCALE" -l "$lang" --statistics
done
