#!/usr/bin/env bash
set -euo pipefail
umask 077
if [[ "${1:-}" == "--help" || $# -ne 1 ]]; then
    printf '%s\n' 'Usage: install-offline.sh /absolute/path/to/linux-wheelhouse' 'Installs files only. It does not start or enable a service, authenticate, or trade.'
    exit 0
fi
if [[ $(id -u) -ne 0 ]]; then printf '%s\n' 'Run the installer as root after reviewing the service unit.' >&2; exit 1; fi
wheelhouse=$(realpath -- "$1")
case "$wheelhouse" in /*) ;; *) exit 1 ;; esac
[[ -d "$wheelhouse" ]] || exit 1
command -v systemd-creds >/dev/null
command -v python3 >/dev/null
installer_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
case "$(uname -m)" in
    x86_64) gateway_arch=amd64 ;;
    aarch64|arm64) gateway_arch=arm64 ;;
    *) printf '%s\n' 'Unsupported Go gateway architecture.' >&2; exit 1 ;;
esac
gateway_source="$installer_dir/../../network/bin/breakout-gateway-linux-$gateway_arch"
python3 - "$gateway_source" "$gateway_arch" <<'PY'
import hashlib
import json
import pathlib
import struct
import sys

binary = pathlib.Path(sys.argv[1])
arch = sys.argv[2]
try:
    data = binary.read_bytes()
    manifest = json.loads(pathlib.Path(str(binary) + '.build.json').read_text())
    machine = {'amd64': 62, 'arm64': 183}[arch]
    valid = (
        data[:6] == b'\x7fELF\x02\x01'
        and len(data) > 64
        and struct.unpack_from('<H', data, 18)[0] == machine
        and manifest.get('target_os') == 'linux'
        and manifest.get('target_arch') == arch
        and manifest.get('protocol_version') == 1
        and manifest.get('go_version') == 'go1.27.4'
        and manifest.get('cgo_enabled') is False
        and manifest.get('bytes') == len(data)
        and manifest.get('sha256') == hashlib.sha256(data).hexdigest()
    )
    if not valid:
        raise ValueError()
except (OSError, ValueError, KeyError, struct.error):
    raise SystemExit('Matching verified Go gateway and build manifest are required.') from None
PY
getent passwd breakout-desk >/dev/null || useradd --system --home-dir /var/lib/breakout-desk --shell /usr/sbin/nologin breakout-desk
install -d -m 0755 /opt/breakout-desk
install -d -m 0755 /opt/breakout-desk/bin
install -m 0755 "$gateway_source" /opt/breakout-desk/bin/breakout-gateway
install -d -m 0700 -o breakout-desk -g breakout-desk /var/lib/breakout-desk
python3 -m venv /opt/breakout-desk/venv
/opt/breakout-desk/venv/bin/python -m pip install --no-index --find-links "$wheelhouse" 'walt-breakout-bot[live,server]'
install -d -m 0700 /etc/credstore.encrypted
if [[ ! -e /etc/credstore.encrypted/breakout-desk.key ]]; then
    python3 -c 'import os; os.write(1, os.urandom(32))' | systemd-creds --with-key=host --name=breakout-key encrypt - /etc/credstore.encrypted/breakout-desk.key
    chmod 0600 /etc/credstore.encrypted/breakout-desk.key
fi
install -m 0644 "$installer_dir/breakout-desk.service" /etc/systemd/system/breakout-desk.service
systemctl daemon-reload
printf '%s\n' 'Installed offline. No service was started.' 'Review pairing and migration, then explicitly run: systemctl enable --now breakout-desk.service'
