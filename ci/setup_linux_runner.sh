#!/usr/bin/env bash
# Prepare an Ubuntu Actions runner for Virgo's native sandbox tests.
set -euo pipefail
missing=()
for tool in "$@"; do
  case "$tool" in
    rg|ripgrep) command -v rg >/dev/null || missing+=(ripgrep) ;;
    *) command -v "$tool" >/dev/null || missing+=("$tool") ;;
  esac
done
command -v bwrap >/dev/null || missing+=(bubblewrap)
if (( ${#missing[@]} )); then
  sudo apt-get update -qq
  sudo apt-get install -y -qq --no-install-recommends "${missing[@]}"
fi
if sysctl kernel.apparmor_restrict_unprivileged_userns >/dev/null 2>&1; then
  sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0
fi
