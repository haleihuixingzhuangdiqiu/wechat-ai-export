#!/bin/bash
set -euo pipefail
base="$(cd "$(dirname "$0")" && pwd)"
exec /usr/bin/python3 -I -S -B "$base/remote_deploy.py" uninstall "$@"
