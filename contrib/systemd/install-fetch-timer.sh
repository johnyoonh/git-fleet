#!/usr/bin/env bash
set -euo pipefail
usage() {
  printf '%s\n' 'Usage: install-fetch-timer.sh [--install|--enable]' \
    'Default: show plan only. --install installs units; --enable also starts timer.'
}
mode="${1:---plan}"
[[ $# -le 1 ]] || { usage >&2; exit 2; }
case "$mode" in
  --help|-h) usage; exit 0 ;;
  --plan|--install|--enable) ;;
  *) usage >&2; exit 2 ;;
esac
[[ "$(uname -s)" == Linux ]] || { echo 'Linux systemd user session required' >&2; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo 'Run as the non-root worker user' >&2; exit 1; }
src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
config="${XDG_CONFIG_HOME:-$HOME/.config}"
dest="$config/systemd/user"
[[ "$mode" != --plan ]] || {
  printf 'Install fetch-only units into %s; timer remains disabled unless --enable.\n' "$dest"
  exit 0
}
[[ -x "$HOME/.local/bin/git-fleet" ]] || { echo 'Install git-fleet at ~/.local/bin/git-fleet first' >&2; exit 1; }
[[ -r "$config/git-fleet/repos.tsv" ]] || { echo 'Create an explicit repos.tsv registry first' >&2; exit 1; }
command -v systemctl >/dev/null
systemctl --user show-environment >/dev/null
for name in git-fleet-fetch.service git-fleet-fetch.timer; do
  if [[ -e "$dest/$name" || -L "$dest/$name" ]]; then
    [[ ! -L "$dest/$name" ]] && cmp -s "$src/$name" "$dest/$name" || {
      printf 'Refusing to overwrite customized unit: %s\n' "$dest/$name" >&2
      exit 1
    }
  fi
done
mkdir -p "$dest"
for name in git-fleet-fetch.service git-fleet-fetch.timer; do
  install -m 0644 "$src/$name" "$dest/$name"
done
systemctl --user daemon-reload
if [[ "$mode" == --enable ]]; then
  systemctl --user enable --now git-fleet-fetch.timer
else
  echo 'Installed; enable explicitly after inspecting registry and policy.'
fi
