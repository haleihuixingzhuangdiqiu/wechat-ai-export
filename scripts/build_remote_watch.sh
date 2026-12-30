#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build/remote
/usr/bin/clang -arch arm64 -fobjc-arc -fblocks -Wall -Wextra \
  -framework Foundation -framework AppKit -framework CoreServices \
  remote/native/watch.m -o build/remote/wxremote-watch
