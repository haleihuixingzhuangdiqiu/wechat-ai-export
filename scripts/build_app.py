#!/usr/bin/env python3
"""Build, inject, ad-hoc sign, and optionally install WeChat 4.2.1.99 (arm64)
with both:
  1) In-window multi-select AI ZIP export (WXSelectionProbe.dylib + WXAIUI.dylib)
  2) Headless background export & CLI daemon (WXHeadlessExport.dylib)

Works directly on stock official WeChat 4.2.1.99 (arm64 / universal) without any
hardcoded user paths. Preserves all untouched nested bundle signatures (XPlayer.app,
WeChatAppEx.app, extensions, frameworks) so codesign --verify --strict passes cleanly.
"""
import argparse
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DYLIB_HEADLESS = ROOT / "build/WXHeadlessExport.dylib"
PREBUILT_DIR = ROOT / "prebuilt/4.2.1.99"
DYLIB_PROBE = PREBUILT_DIR / "WXSelectionProbe.dylib"
DYLIB_AIUI = PREBUILT_DIR / "WXAIUI.dylib"

DIST_APP = ROOT / "dist/WeChat-ai-export.app"
DEFAULT_SRC_APP = Path("/Applications/WeChat.app")
DEFAULT_BACKUP_DIR = Path.home() / "WeChat-ai-export-backup"
BACKUP_NAME = "WeChat-4.2.1.99-original.app"

KNOWN_WECHAT_DYLIB_UUIDS = {
    "79E0571F-ED41-4320-8A27-C9B8436147C3",  # WeChat 4.2.1.99 (270691) arm64
    "4C4C4409-5555-3144-A187-FD6B93754F19",  # WeChat 4.2.1.99 (270691) arm64 variant
}

LOAD_PROBE = "@executable_path/../Frameworks/WXSelectionProbe.dylib"
LOAD_HEADLESS = "@executable_path/../Frameworks/WXHeadlessExport.dylib"


def run(cmd, **kw):
    print(f"$ {' '.join(map(str, cmd))}")
    return subprocess.run(cmd, check=True, **kw)


def sign_adhoc(target: Path, entitlements: Path = None):
    cmd = ["codesign", "--force", "--sign", "-"]
    if entitlements:
        cmd += ["--entitlements", str(entitlements)]
    cmd.append(str(target))
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"codesign failed for {target}: {r.stderr.strip()}")


def write_clean_entitlements(src_app: Path, out_plist: Path):
    """Extract entitlements directly from the user's WeChat.app and strip Apple
    developer team / keychain bindings that conflict with local ad-hoc signing."""
    raw = subprocess.check_output(
        ["codesign", "-d", "--entitlements", "-", "--xml", str(src_app)],
        stderr=subprocess.DEVNULL,
    )
    d = plistlib.loads(raw)
    for bad in (
        "com.apple.application-identifier",
        "com.apple.developer.team-identifier",
        "keychain-access-groups",
        "com.apple.developer.associated-domains",
        "com.apple.developer.aps-environment",
    ):
        d.pop(bad, None)
    # Ensure local loopback HTTP IPC & sandbox operation remain permitted
    d["com.apple.security.network.server"] = True
    d["com.apple.security.network.client"] = True
    with out_plist.open("wb") as f:
        plistlib.dump(d, f, fmt=plistlib.FMT_XML)


def verify_source_wechat(src_app: Path, skip_uuid_check: bool = False):
    info_path = src_app / "Contents/Info.plist"
    if not info_path.is_file():
        raise FileNotFoundError(f"Invalid WeChat.app (missing Info.plist): {src_app}")
    with info_path.open("rb") as f:
        info = plistlib.load(f)
    ver = str(info.get("CFBundleShortVersionString", ""))
    build = str(info.get("CFBundleVersion", ""))
    if not ver.startswith("4.2.1"):
        raise RuntimeError(
            f"Unsupported WeChat version at {src_app}: {ver} (build {build}). "
            f"This release targets macOS WeChat 4.2.1.99 (build 270691, arm64)."
        )
    wechat_dylib = src_app / "Contents/Frameworks/wechat.dylib"
    if not wechat_dylib.is_file():
        raise FileNotFoundError(f"Missing wechat.dylib inside {src_app}")
    out = subprocess.check_output(["dwarfdump", "--uuid", str(wechat_dylib)], text=True)
    uuids = re.findall(r"UUID:\s*([0-9A-Fa-f-]+)\s*\(arm64\)", out)
    if not uuids:
        raise RuntimeError(f"No arm64 slice found in {wechat_dylib}. Apple Silicon macOS is required.")
    actual_uuid = uuids[0].upper()
    print(f"[INFO] Source WeChat {ver} ({build}), wechat.dylib arm64 UUID: {actual_uuid}")
    if not skip_uuid_check and actual_uuid not in KNOWN_WECHAT_DYLIB_UUIDS:
        print(
            f"[WARN] wechat.dylib UUID {actual_uuid} is not in known 4.2.1.99 UUID set "
            f"({', '.join(sorted(KNOWN_WECHAT_DYLIB_UUIDS))}). "
            f"WXHeadlessExport.dylib will still verify all 28 instruction guards at runtime."
        )


def _append_load_dylib_to_arm64_buf(arm_buf: bytearray, dylib_path: str):
    path_bytes = dylib_path.encode("utf-8") + b"\x00"
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, res = struct.unpack_from("<8I", arm_buf, 0)
    if magic != 0xfeedfacf or cputype != 0x0100000c:
        raise RuntimeError(f"Unexpected arm64 Mach-O header: magic={hex(magic)} cputype={hex(cputype)}")

    cmdsize = 24 + len(path_bytes)
    if cmdsize % 8:
        cmdsize += 8 - (cmdsize % 8)
    # LC_LOAD_DYLIB (0x0c), cmdsize, name_offset=24, timestamp=2, current_ver=0, compat_ver=0
    lc_bytes = struct.pack("<6I", 0x0c, cmdsize, 24, 2, 0, 0) + path_bytes
    lc_bytes = lc_bytes.ljust(cmdsize, b"\x00")

    insert_pos = 32 + sizeofcmds
    if not all(b == 0 for b in arm_buf[insert_pos:insert_pos + cmdsize]):
        raise RuntimeError("Mach-O header padding is insufficient for additional LC_LOAD_DYLIB!")
    arm_buf[insert_pos:insert_pos + cmdsize] = lc_bytes
    struct.pack_into("<2I", arm_buf, 16, ncmds + 1, sizeofcmds + cmdsize)


def inject_load_dylibs_arm64(wechat_bin: Path, load_paths: list[str], work_dir: Path):
    otool_out = subprocess.check_output(["otool", "-L", "-arch", "arm64", str(wechat_bin)], text=True)
    missing = [p for p in load_paths if p not in otool_out]
    if not missing:
        print(f"[INFO] All requested LC_LOAD_DYLIB entries already present: {load_paths}")
        return

    lipo_info = subprocess.check_output(["lipo", "-info", str(wechat_bin)], text=True)
    is_fat = "Architectures in the fat file" in lipo_info

    tmp_x64 = work_dir / "tmp_wechat_x86_64"
    tmp_arm = work_dir / "tmp_wechat_arm64"
    try:
        if is_fat:
            run(["lipo", str(wechat_bin), "-thin", "x86_64", "-output", str(tmp_x64)])
            run(["lipo", str(wechat_bin), "-thin", "arm64", "-output", str(tmp_arm)])
        else:
            shutil.copy2(wechat_bin, tmp_arm)

        arm_buf = bytearray(tmp_arm.read_bytes())
        for p in missing:
            _append_load_dylib_to_arm64_buf(arm_buf, p)
        tmp_arm.write_bytes(arm_buf)

        otool_check = subprocess.check_output(["otool", "-L", str(tmp_arm)], text=True)
        for p in load_paths:
            if p not in otool_check:
                raise RuntimeError(f"Failed verifying injected LC_LOAD_DYLIB: {p}")

        if is_fat:
            run(["lipo", "-create", str(tmp_x64), str(tmp_arm), "-output", str(wechat_bin)])
        else:
            shutil.copy2(tmp_arm, wechat_bin)
        wechat_bin.chmod(0o755)
    finally:
        tmp_x64.unlink(missing_ok=True)
        tmp_arm.unlink(missing_ok=True)
    print(f"[OK] Injected LC_LOAD_DYLIB entries into arm64 slice: {missing}")


def build_staged_app(src_app: Path, headless_only: bool = False, skip_uuid_check: bool = False):
    if not DYLIB_HEADLESS.is_file():
        raise FileNotFoundError(f"Missing {DYLIB_HEADLESS}. Run `bash scripts/build_dylib.sh` first.")
    if not headless_only:
        if not DYLIB_PROBE.is_file() or not DYLIB_AIUI.is_file():
            raise FileNotFoundError(
                f"Missing prebuilt multi-select UI dylibs under {PREBUILT_DIR}. "
                f"Use --headless-only if you only want the open-source headless module."
            )
    if not src_app.is_dir():
        raise FileNotFoundError(f"Source WeChat.app not found at {src_app}")

    verify_source_wechat(src_app, skip_uuid_check=skip_uuid_check)

    DIST_APP.parent.mkdir(parents=True, exist_ok=True)
    if DIST_APP.exists():
        shutil.rmtree(DIST_APP)

    run(["ditto", str(src_app), str(DIST_APP)])
    subprocess.run(["xattr", "-cr", str(DIST_APP)], check=False)

    fw_dir = DIST_APP / "Contents/Frameworks"
    injected_loads = []
    signed_dylibs = []

    if not headless_only:
        for src_lib in (DYLIB_AIUI, DYLIB_PROBE):
            dst_lib = fw_dir / src_lib.name
            shutil.copy2(src_lib, dst_lib)
            dst_lib.chmod(0o755)
            sign_adhoc(dst_lib)
            signed_dylibs.append(dst_lib)
        injected_loads.append(LOAD_PROBE)

    dst_headless = fw_dir / "WXHeadlessExport.dylib"
    shutil.copy2(DYLIB_HEADLESS, dst_headless)
    dst_headless.chmod(0o755)
    sign_adhoc(dst_headless)
    signed_dylibs.append(dst_headless)
    injected_loads.append(LOAD_HEADLESS)

    wechat_bin = DIST_APP / "Contents/MacOS/WeChat"
    inject_load_dylibs_arm64(wechat_bin, injected_loads, ROOT / "build")

    # Extract & clean entitlements from the user's WeChat.app, then sign ONLY the main bundle
    # (nested bundles like XPlayer.app, WeChatAppEx.app keep their original valid signatures).
    ent_path = ROOT / "build/entitlements.plist"
    write_clean_entitlements(src_app, ent_path)
    sign_adhoc(DIST_APP, ent_path)
    print(f"[OK] Signed plugins and main bundle: {DIST_APP}")

    run(["codesign", "--verify", "--strict", "--verbose=2", str(DIST_APP)])
    for d in signed_dylibs:
        run(["codesign", "--verify", "--strict", str(d)])
    print(f"[PASS] Staged app verified cleanly: {DIST_APP}")


def install_to_applications(backup_dir: Path, skip_uuid_check: bool = False):
    r = subprocess.run(["pgrep", "-x", "WeChat"], capture_output=True)
    if r.returncode == 0:
        print("错误：微信当前正在运行，请先彻底退出微信（Cmd+Q）后再执行安装。", file=sys.stderr)
        sys.exit(1)

    verify_source_wechat(DEFAULT_SRC_APP, skip_uuid_check=skip_uuid_check)
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_app = backup_dir / BACKUP_NAME
    if not backup_app.exists():
        backup_tmp = backup_dir / (BACKUP_NAME + ".tmp")
        if backup_tmp.exists():
            shutil.rmtree(backup_tmp)
        run(["ditto", str(DEFAULT_SRC_APP), str(backup_tmp)])
        run(["codesign", "--verify", "--strict", str(backup_tmp)])
        backup_tmp.rename(backup_app)
        print(f"[OK] Atomically backed up original WeChat to {backup_app}")
    else:
        print(f"[INFO] Original backup already exists at {backup_app}, keeping untouched.")

    tmp_target = Path("/Applications/WeChat.app.new")
    old_target = Path("/Applications/WeChat.app.old")
    if tmp_target.exists():
        shutil.rmtree(tmp_target)
    if old_target.exists():
        shutil.rmtree(old_target)

    run(["ditto", str(DIST_APP), str(tmp_target)])
    run(["codesign", "--verify", "--strict", str(tmp_target)])

    DEFAULT_SRC_APP.rename(old_target)
    try:
        tmp_target.rename(DEFAULT_SRC_APP)
        run(["codesign", "--verify", "--strict", str(DEFAULT_SRC_APP)])
    except Exception:
        if DEFAULT_SRC_APP.exists():
            shutil.rmtree(DEFAULT_SRC_APP)
        old_target.rename(DEFAULT_SRC_APP)
        raise
    shutil.rmtree(old_target)
    print("[PASS] Installed verified WeChat with AI export + headless CLI to /Applications/WeChat.app")


def main():
    ap = argparse.ArgumentParser(
        description="Build and install macOS WeChat 4.2.1.99 with Multi-Select AI ZIP Export & Headless CLI."
    )
    ap.add_argument("--src", type=Path, default=DEFAULT_SRC_APP, help="Source WeChat.app path (default: /Applications/WeChat.app)")
    ap.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR, help="Directory to store original WeChat backup")
    ap.add_argument("--headless-only", action="store_true", help="Install only the open-source headless module (skip multi-select UI dylibs)")
    ap.add_argument("--skip-uuid-check", action="store_true", help="Skip strict wechat.dylib UUID check (advanced)")
    ap.add_argument("--install", action="store_true", help="Backup & atomically replace /Applications/WeChat.app (WeChat must be quit)")
    args = ap.parse_args()

    build_staged_app(args.src, headless_only=args.headless_only, skip_uuid_check=args.skip_uuid_check)
    if args.install:
        install_to_applications(args.backup_dir, skip_uuid_check=args.skip_uuid_check)


if __name__ == "__main__":
    main()
