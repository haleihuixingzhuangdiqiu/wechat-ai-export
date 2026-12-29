#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD="$ROOT/build"
mkdir -p "$BUILD"

SDK="$(xcrun --show-sdk-path)"
TARGET="arm64-apple-macos15.0"

echo "[1/4] Compiling ARM64 ABI trampolines..."
xcrun clang -arch arm64 -mmacosx-version-min=15.0 -c "$ROOT/src/native_trampolines.s" -o "$BUILD/native_trampolines.o"

echo "[2/4] Compiling Swift offline SpeechTranscriber helper..."
xcrun swiftc \
    -target "$TARGET" \
    -sdk "$SDK" \
    -O \
    -parse-as-library \
    -c "$ROOT/src/speech_swift.swift" \
    -o "$BUILD/speech_swift.o"

echo "[3/4] Compiling ObjC++ core modules..."
COMMON_CXXFLAGS=(
    -arch arm64
    -mmacosx-version-min=15.0
    -std=c++20
    -O2
    -fobjc-arc
    -fvisibility=hidden
    -Wall -Wextra -Wno-unused-parameter
    -isysroot "$SDK"
    -I"$ROOT/src"
)

xcrun clang++ "${COMMON_CXXFLAGS[@]}" -c "$ROOT/src/zip_writer.mm" -o "$BUILD/zip_writer.o"
xcrun clang++ "${COMMON_CXXFLAGS[@]}" -c "$ROOT/src/wechat_bridge.mm" -o "$BUILD/wechat_bridge.o"
xcrun clang++ "${COMMON_CXXFLAGS[@]}" -c "$ROOT/src/exporter.mm" -o "$BUILD/exporter.o"
xcrun clang++ "${COMMON_CXXFLAGS[@]}" -c "$ROOT/src/ipc_server.mm" -o "$BUILD/ipc_server.o"
xcrun clang++ "${COMMON_CXXFLAGS[@]}" -c "$ROOT/src/entry.mm" -o "$BUILD/entry.o"

echo "[4/4] Linking WXHeadlessExport.dylib..."
SWIFT_LIB_DIR="$(dirname "$(xcrun --find swiftc)")/../lib/swift/macosx"
xcrun clang++ \
    -arch arm64 \
    -mmacosx-version-min=15.0 \
    -dynamiclib \
    -isysroot "$SDK" \
    -install_name "@executable_path/../Frameworks/WXHeadlessExport.dylib" \
    -Wl,-rpath,/usr/lib/swift \
    -L"$SWIFT_LIB_DIR" \
    -framework Foundation \
    -framework AVFoundation \
    -framework Speech \
    -framework CoreMedia \
    -lz \
    -lswiftCore \
    -lswiftFoundation \
    -lswift_Concurrency \
    "$BUILD/native_trampolines.o" \
    "$BUILD/speech_swift.o" \
    "$BUILD/zip_writer.o" \
    "$BUILD/wechat_bridge.o" \
    "$BUILD/exporter.o" \
    "$BUILD/ipc_server.o" \
    "$BUILD/entry.o" \
    -o "$BUILD/WXHeadlessExport.dylib"

chmod 755 "$BUILD/WXHeadlessExport.dylib"
chmod 755 "$ROOT/cli/wxexport"
codesign --force --sign - "$BUILD/WXHeadlessExport.dylib"
echo "[OK] Built & ad-hoc signed: $BUILD/WXHeadlessExport.dylib"
ls -lh "$BUILD/WXHeadlessExport.dylib"
otool -L "$BUILD/WXHeadlessExport.dylib"
