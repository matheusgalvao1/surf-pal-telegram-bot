#!/usr/bin/env bash
# Re-copy the surf-pal skill from a local checkout of the surf-pal repo.
# The container must be self-contained, so the skill is vendored here rather
# than fetched at build time.
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
src="${SURF_PAL_REPO:-$repo_root/../surf-pal}/skills/surf-pal"
dest="$repo_root/skills/surf-pal"

if [[ ! -f "$src/SKILL.md" ]]; then
  echo "No SKILL.md at $src" >&2
  echo "Set SURF_PAL_REPO=/path/to/surf-pal and retry." >&2
  exit 1
fi

if [[ -d "$dest" ]] && diff -rq "$src" "$dest" >/dev/null 2>&1; then
  echo "Already in sync with $src"
  exit 0
fi

mkdir -p "$repo_root/skills"
rsync -a --delete "$src/" "$dest/"
# MIT requires the notice to travel with the vendored skill.
cp "${SURF_PAL_REPO:-$repo_root/../surf-pal}/LICENSE" "$dest/LICENSE"
echo "Synced $src -> skills/surf-pal"
