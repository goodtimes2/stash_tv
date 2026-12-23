#!/usr/bin/env bash
# Install (or update) the IP_SMASH UI plugin in a Stash plugins directory.
#
#   ./scripts/install-plugin.sh /path/to/stash/config/plugins
#
# For the Docker stacks in this workspace that is usually:
#   ./scripts/install-plugin.sh ../stash-test/config/plugins
# Then use Settings -> Plugins -> Reload plugins in Stash.
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 /path/to/stash/config/plugins" >&2
  exit 2
fi

src="$(cd "$(dirname "$0")/.." && pwd)/stash-plugin"
dest="$1/ip_smash"

mkdir -p "$1"
rm -rf "$dest"
cp -r "$src" "$dest"
echo "Installed IP_SMASH plugin to $dest"
echo "Reload plugins in Stash (Settings -> Plugins -> Reload plugins)."
