"""Fresh control-socket evidence is required. A saved success never implies liveness."""
import asyncio
import ctypes
import json
import os
import stat
import subprocess
import time
from pathlib import Path

from .ask_server import peer
from .wechat_client import decode, read_private

LABEL = "com.wxexport.wxremote-bridge"
BINARY = Path("Applications/WXRemoteBridge.app/Contents/MacOS/WXRemoteBridge")
RUNTIME = Path(".local/share/wxremote-bridge")


def loaded():
    try:
        return subprocess.run(["/bin/launchctl","print",f"gui/{os.getuid()}/{LABEL}"],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=3).returncode == 0
    except (OSError,subprocess.TimeoutExpired):
        return False


def birth(pid):
    values = (ctypes.c_uint64*12)()
    if (type(pid) is not int or pid<=1 or ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(
            pid,0,ctypes.byref(values)) or not values[10]):
        raise ProcessLookupError("unverifiable process")
    return str(values[10])


def report(*, access="missing", watcher="unavailable", ipc="offline", identity="unverified",
           policy="disabled", running=False, lock_owned=False, registered=False, error=None, **extras):
    ipc = ipc.lower()
    if access not in ("ok","missing","permission_denied","tcc_blocked"):
        access = "permission_denied"
    if access != "ok":
        error = error or access
        if access=="missing":
            ipc = "offline"
    if ipc=="online" and policy=="blocked":
        error = "policy_blocked"
    ready = bool(running and lock_owned and access=="ok" and watcher=="kqueue+fsevents" and
                 ipc=="online" and identity=="verified" and policy=="ready" and not error)
    return dict(loaded=registered,running=running,lock_owned=lock_owned,access=access,watcher=watcher,
                ipc=ipc,identity=identity,policy=policy,last_error=error,checked_at=int(time.time()),
                healthy=ready,ready=ready,**extras)


def fallback(root, registered, now=None):
    now = int(time.time()) if now is None else now
    try:
        data = read_private(root/"launcher-health.json")
        if (not data.get("launch_id") or type(data.get("checked_at")) is not int
                or not 0 <= now-data["checked_at"] <= 60):
            return report(registered=registered,error="stale_snapshot")
        access = data["access"]
        error = data.get("last_error") or "not_running"
        if error not in ("tcc_blocked","permission_denied","missing","watcher_unavailable","coordinator_failed",
                         "not_running","launcher_failed","identity_unverified","snapshot_failed","watch_failed"):
            error = "launcher_failed"
        return report(registered=registered,access=access,error=error,
                      snapshot_at=data["checked_at"],preflight_watcher=data.get("watcher"))
    except (KeyError,ValueError,OSError,TypeError):
        return report(registered=registered,error="no_live_control")


async def control(root, op, **params):
    path = root/"control.sock"
    st = path.lstat()
    if (not stat.S_ISSOCK(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode & 0o077
            or root.resolve(strict=True)!=root):
        raise PermissionError("insecure control endpoint")
    reader,writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path),limit=16384),2)
    try:
        sock = writer.get_extra_info("socket")
        peer(sock)
        pid = sock.getsockopt(0,2)
        start = birth(pid)
        writer.write(json.dumps(dict(params,op=op)).encode()+b"\n")
        await writer.drain()
        data = decode(await asyncio.wait_for(reader.readline(),60 if op in
                      ("reconcile","await-baseline","validate-cutover") else 12))
        if (op in ("doctor","health") and (data.get("pid")!=pid or data.get("birth")!=start
                or not data.get("launch_id") or not 0 <= time.time()-data["checked_at"] <= 15)):
            raise ValueError("stale control endpoint")
        return data
    finally:
        writer.close()


async def health(root, op="health", **params):
    registered = await asyncio.to_thread(loaded)
    try:
        response = await control(root,op,**params)
        response["loaded"] = registered
        return response
    except (OSError,ValueError,asyncio.TimeoutError,KeyError,TypeError):
        return fallback(root,registered)


def preflight(binary):
    try:
        result = subprocess.run([str(binary),"preflight-only"],capture_output=True,timeout=15,check=False)
        data = decode(result.stdout)
        return report(access=data["access"],watcher=data["watcher"],error=data.get("last_error"),
                      checks=data.get("checks",{}),launch_id=data.get("launch_id"))
    except (OSError,ValueError,KeyError,TypeError,subprocess.TimeoutExpired) as exc:
        access = "tcc_blocked" if getattr(exc,"errno",None)==1 else "permission_denied"
        return report(access=access,error="launcher_failed")
