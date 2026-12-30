#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
output=build/remote/wxremote-speech
if [[ $# -ne 0 ]]; then
    [[ $# -eq 2 && $1 == --output ]] || { echo "usage: $0 [--output PATH]" >&2; exit 2; }
    output=$2
fi
mkdir -p "$(dirname "$output")" build/remote/swift-cache
/usr/bin/swiftc -parse-as-library -module-cache-path build/remote/swift-cache \
    -framework Speech -framework Foundation remote/native/speech.swift -o "$output"
