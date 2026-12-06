#!/usr/bin/env bash
set -euo pipefail

VENDOR_DIR="/opt/docker-stacks/inkforge/.agents/skills/vendor"
mkdir -p "$VENDOR_DIR"

REPOS=(
  "danjdewhurst/story-skills"
  "forsonny/Claude-Code-Novel-Writer"
  "haowjy/creative-writing-skills"
  "Nanako0129/sepia"
  "blader/humanizer"
  "seyedehsanhadi/sloptrim"
)

for repo in "${REPOS[@]}"; do
  name="${repo##*/}"
  target="$VENDOR_DIR/$name"
  echo ">>> Syncing $repo -> $target"
  rm -rf "$target"
  if git clone --depth 1 "https://github.com/${repo}.git" "$target" 2>/dev/null; then
    rm -rf "$target/.git"
    echo "    ✓ Synced $name"
  else
    echo "    ! Skipped $repo (not accessible or renamed)"
  fi
done
