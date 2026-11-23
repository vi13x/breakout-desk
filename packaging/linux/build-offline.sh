#!/usr/bin/env bash
set -euo pipefail
if [[ $# -ne 2 ]]; then printf '%s\n' 'Usage: build-offline.sh /path/to/linux-wheelhouse /path/to/output-directory'; exit 1; fi
wheelhouse=$(realpath -- "$1")
destination=$(realpath -m -- "$2")
[[ -d "$wheelhouse" ]] || exit 1
mkdir -p -- "$destination"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
task_stage=$(mktemp -d "$destination/breakout-linux.XXXXXXXX")
mkdir -- "$task_stage/wheelhouse"
cp -- "$wheelhouse"/*.whl "$task_stage/wheelhouse/"
cp -- "$script_dir/install-offline.sh" "$script_dir/breakout-desk.service" "$task_stage/"
chmod 0755 "$task_stage/install-offline.sh"
tar -C "$task_stage" -czf "$destination/BreakoutDesk-Linux-Offline.tar.gz" .
sha256sum "$destination/BreakoutDesk-Linux-Offline.tar.gz" > "$destination/BreakoutDesk-Linux-Offline.tar.gz.sha256"
printf '%s\n' "$destination/BreakoutDesk-Linux-Offline.tar.gz"
