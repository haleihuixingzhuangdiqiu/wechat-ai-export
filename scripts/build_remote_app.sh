#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
identity=${WXREMOTE_SIGN_IDENTITY:--}
target=build/remote/WXRemoteBridge.app
mkdir -p build/remote
temp="$(mktemp -d build/remote/app.XXXXXXXX)"
trap 'rm -rf "$temp"' EXIT
app="$temp/WXRemoteBridge.app"
resources="$app/Contents/Resources"
mkdir -p "$app/Contents/MacOS" "$resources"/{remote,cli,config,integrations/antigravity} "$app/Contents/Helpers"
cp remote/native/Info.plist "$app/Contents/"
cp remote/*.py remote/schema.sql "$resources/remote/"
cp cli/wxremote cli/wx-ask "$resources/cli/"
cp config/wxremote.example.json "$resources/config/"
cp integrations/antigravity/{wx_ask_mcp.py,hook.py} "$resources/integrations/antigravity/"
/usr/bin/clang -arch arm64 -fobjc-arc -fblocks -Wall -Wextra -DWXREMOTE_EMBEDDED \
    -framework Foundation -framework AppKit -framework CoreServices \
    remote/native/{launcher,container_access,watch}.m -o "$app/Contents/MacOS/WXRemoteBridge"
bash scripts/build_remote_watch.sh
bash scripts/build_remote_speech.sh --output build/remote/wxremote-speech
cp build/remote/wxremote-speech "$app/Contents/Helpers/"
for item in "$app/Contents/Helpers/wxremote-speech" "$app"; do
    /usr/bin/codesign --force --options runtime --timestamp=none --sign "$identity" "$item"
done
/usr/bin/codesign --verify --strict --deep "$app"
if [[ -e "$target" ]]; then mv "$target" "$temp/previous.app"; fi
mv "$app" "$target"
/usr/bin/codesign --verify --strict --deep "$target"
