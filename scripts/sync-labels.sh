#!/usr/bin/env bash
# Create or update the repository's labels from .github/labels.yml with the gh CLI.
# Run by hand by a maintainer:  scripts/sync-labels.sh [--dry-run] [owner/repo]
# It only creates and edits labels; it never deletes one that isn't in the file.
set -euo pipefail

dry=0
if [[ "${1:-}" == "--dry-run" ]]; then
  dry=1
  shift
fi
repo="${1:-}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
file="$here/../.github/labels.yml"

command -v gh >/dev/null || { echo "needs the gh CLI: https://cli.github.com" >&2; exit 1; }
[[ -f "$file" ]] || { echo "not found: $file" >&2; exit 1; }

args=()
[[ -n "$repo" ]] && args=(--repo "$repo")

# the file is a flat list of name/color/description entries, so a small reader is enough (no yq needed)
name="" color="" desc=""
apply() {
  [[ -z "$name" ]] && return 0
  if [[ $dry -eq 1 ]]; then
    printf 'would apply: %s (#%s) %s\n' "$name" "$color" "$desc"
  else
    gh label create "$name" --color "$color" --description "$desc" --force ${args[@]+"${args[@]}"}
  fi
  name="" color="" desc=""
}
unquote() { local v="$1"; v="${v#\"}"; v="${v%\"}"; printf '%s' "$v"; }

while IFS= read -r line || [[ -n "$line" ]]; do
  case "$line" in
    "- name: "*) apply; name="$(unquote "${line#- name: }")" ;;
    "  color: "*) color="$(unquote "${line#  color: }")" ;;
    "  description: "*) desc="$(unquote "${line#  description: }")" ;;
  esac
done <"$file"
apply
