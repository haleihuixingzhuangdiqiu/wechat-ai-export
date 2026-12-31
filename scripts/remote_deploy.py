"""Local operator entry points. Dry runs return before HOME access or service calls."""
import argparse
import asyncio
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import plistlib
import select
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from remote.health import BINARY, LABEL, RUNTIME, birth, control, health, loaded
from remote.identity import OWNER, private_dir, server_id
from remote.store import secure_root
from remote.wechat_client import decode, read_private


class Blocked(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Blocked(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path, limit=8*1024*1024):
    require(path.parent.resolve(strict=True)==path.parent,"parent is not canonical")
    fd = os.open(path,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
    with os.fdopen(fd,"rb") as source:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and info.st_nlink==1
                and info.st_size<=limit,"unsafe local file")
        data = source.read(limit+1)
        require(len(data)==info.st_size,"local file changed")
        return data


def directory(path):
    require(path.resolve()==path,"linked path")
    path.mkdir(parents=True,exist_ok=True,mode=0o700)
    private_dir(path)


def atomic(path, data, *, before=None, mode=0o600):
    """No overwrite without an expected digest. Caller owns the deployment transaction."""
    private_dir(path.parent)
    fd,tmp = tempfile.mkstemp(dir=path.parent,prefix=".wxremote-")
    try:
        with os.fdopen(fd,"wb") as out:
            os.fchmod(out.fileno(),mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if before is None:
            os.link(tmp,path)  # no-clobber, including dangling links
            os.unlink(tmp)
        else:
            require(digest(read(path))==before,"file changed externally")
            os.replace(tmp,path)
        d = os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        Path(tmp).unlink(missing_ok=True)


def serialized(obj):
    return (json.dumps(obj,ensure_ascii=False,sort_keys=True,indent=2)+"\n").encode()


def invoke(*args, timeout=15):
    return subprocess.run([str(a) for a in args],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,check=True,timeout=timeout).stdout


def verify(app):
    invoke("/usr/bin/codesign","--verify","--strict","--deep",app)


def tree_digest(root):
    value = hashlib.sha256()
    require(root.resolve(strict=True)==root,"linked application")
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(),"unexpected application link")
        if path.is_file():
            value.update(str(path.relative_to(root)).encode()+b"\x00"+digest(read(path,64*1024*1024)).encode())
    return value.hexdigest()


@dataclass(frozen=True)
class Location:
    home: Path

    @property
    def binary(self):
        return self.home/BINARY

    @property
    def app(self):
        return self.binary.parents[2]

    @property
    def runtime(self):
        return self.home/RUNTIME

    @property
    def data(self):
        return self.home/".local/share/wxremote-install"

    @property
    def legacy(self):
        return self.home/".local/bin/wxremote-bridge"

    @property
    def policy(self):
        return self.home/"Library/Containers/com.tencent.xinWeChat/Data/Library/Application Support/WXHeadlessExport/send_allowlist.json"

    @property
    def state(self):
        return self.home/".config/wxexport/remote_bridge_state.json"

    @property
    def plist(self):
        return self.home/"Library/LaunchAgents"/(LABEL+".plist")

    @property
    def manifest(self):
        return self.data/"installed.json"

    @property
    def job(self):
        return f"gui/{os.getuid()}/{LABEL}"

    def agent(self, mode):
        require(mode in ("preflight-only","run"),"unexpected launch mode")
        cfg = plistlib.loads((BASE/"config"/(LABEL+".plist")).read_bytes())
        cfg["ProgramArguments"] = [str(self.binary),mode,"--launch-agent"]
        return plistlib.dumps(cfg)

    def files(self, global_config):
        mapping = {}
        for cmd in ("wxremote","wx-ask"):
            script = self.app/"Contents/Resources/cli"/cmd
            line = "#!/bin/bash\nexec /usr/bin/python3 -I -S -B "+shlex.quote(str(script))+' "$@"\n'
            mapping[self.home/".local/bin"/cmd] = (line.encode(),0o700)
        if global_config:
            integration = BASE/"integrations/antigravity"
            for target in ("rules/wx-remote.md","skills/wx-remote/SKILL.md"):
                mapping[self.home/".gemini/config"/target] = ((integration/Path(target).name).read_bytes(),0o600)
        return mapping


def install_files(loc, global_config):
    src = BASE/"build/remote/WXRemoteBridge.app"
    verify(src)
    files = loc.files(global_config)
    for path in [loc.app,loc.manifest,loc.plist,*files]:
        require(not os.path.lexists(path),"install target exists; preserve it")
        require(path.parent.resolve()==path.parent,"untrusted install parent")
    for path in (loc.runtime,loc.data,loc.app.parent,loc.plist.parent,*(p.parent for p in files)):
        directory(path)
    secure_root(loc.runtime)
    secure_root(loc.data)
    config = loc.runtime/"wxremote.json"
    if not os.path.lexists(config):
        atomic(config,serialized(dict(account_id=OWNER,account_dir=OWNER+"_0000",
                                     channels=[OWNER],send_enabled=False,
                                     workspace=str(BASE),anchor_svr=None,anchor_time=None)))
    with tempfile.TemporaryDirectory(dir=loc.app.parent) as tmp:
        staged = Path(tmp)/loc.app.name
        shutil.copytree(src,staged,symlinks=True)
        verify(staged)
        tree = tree_digest(staged)
        staged.rename(loc.app)
    for path,(content,mode) in files.items():
        atomic(path,content,mode=mode)
    atomic(loc.plist,loc.agent("preflight-only"))
    atomic(loc.manifest,serialized(dict(app=tree,global_config=global_config,
           files={str(p.relative_to(loc.home)):digest(v[0]) for p,v in files.items()})))


def check_install(loc):
    manifest = read_private(loc.manifest)
    require(manifest["app"]==tree_digest(loc.app),"installed app changed")
    verify(loc.app)
    require(read(loc.plist) in (loc.agent("preflight-only"),loc.agent("run")),"agent changed")
    return manifest


def remove_files(loc):
    manifest = check_install(loc)
    require(not os.path.lexists(loc.runtime/"active.json"),"disable the active cutover first")
    for path in loc.files(manifest["global_config"]):
        if not os.path.lexists(path):
            continue
        if digest(read(path))==manifest["files"][str(path.relative_to(loc.home))]:
            path.unlink()
        else:
            print("Preserved modified integration",path.name)
    loc.plist.unlink()
    shutil.rmtree(loc.app)
    loc.manifest.unlink()


def apply_policy(path, saved, authorized, owner=OWNER):
    data = read(saved)
    original = decode(data)
    ids = original.get("allowlist")
    require(type(ids) is list and all(isinstance(v,str) for v in ids),"unknown policy schema")
    require(read(path)==data,"policy changed since backup")
    if not authorized:
        require(original.get("enabled") is True and owner in ids,"owner not authorized")
        return None
    require(original.get("enabled") is True,"enabling a disabled global policy needs separate review")
    updated = dict(original,allowlist=list(dict.fromkeys(ids+[owner])),
                   min_interval_seconds=1,max_per_minute=20)
    raw = serialized(updated)
    atomic(saved.parent/"policy.intended",raw)
    atomic(path,raw,before=digest(data))
    require(read(path)==raw,"policy changed during update")
    return digest(raw)


def restore_policy(path, saved):
    intended = saved.parent/"policy.intended"
    if not intended.exists() or read(path)==read(saved):
        return
    atomic(path,read(saved),before=digest(read(intended)))


def lock_inode(lock):
    st = lock.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_nlink==1,"unsafe bridge.lock")
    return st.st_dev,st.st_ino


@contextlib.contextmanager
def claim(lock, expected):
    require(lock_inode(lock)==tuple(expected),"lock inode changed")
    fd = os.open(lock,os.O_RDWR|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        require(os.path.samestat(os.fstat(fd),lock.lstat()) and lock_inode(lock)==tuple(expected),
                "lock changed during claim")
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Owner:
    pid: int
    uid: int
    started: str
    executable: str
    entry: str


def owner(lock, entry):
    # Verify an exclusive BSD flock is actively held, then prove a sole matching holder on this inode.
    expected_ino = lock_inode(lock)[1]
    fd = os.open(lock,os.O_RDWR|os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            fcntl.flock(fd,fcntl.LOCK_UN)
            raise Blocked("bridge.lock is not exclusively held")
        except BlockingIOError:
            pass
    finally:
        os.close(fd)
    raw = invoke("/usr/sbin/lsof","-nP","-Fpuifl",lock).decode()
    holders = set()
    pid = uid = None
    has_fd = False
    for line in raw.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
            has_fd = False
        elif line.startswith("u"):
            uid = int(line[1:])
        elif line.startswith("f"):
            has_fd = True
        elif line == "lW" and pid is not None and uid is not None:
            holders.add((pid,uid))
        elif line.startswith("i") and has_fd and pid is not None and uid is not None:
            if line[1:] == str(expected_ino):
                holders.add((pid,uid))
    holders.discard((os.getpid(),os.getuid()))
    require(len(holders)==1,"cannot prove sole lock owner")
    pid,uid = next(iter(holders))
    require(uid==os.getuid() and pid>1 and pid!=os.getpid(),"foreign lock owner")
    started = birth(pid)
    proc = invoke("/bin/ps","-ww","-p",pid,"-o","uid=,command=").decode().strip().split(None,1)
    require(len(proc)==2 and int(proc[0])==uid,"owner uid mismatch")
    args = shlex.split(proc[1])
    exe = ctypes.create_string_buffer(4096)
    require(ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid,exe,len(exe))>0,
            "cannot verify legacy executable")
    executable = Path(os.fsdecode(exe.value))
    require(executable.name.lower().startswith("python") and
            Path(args[0]).name.lower().startswith("python") and str(entry) in args[1:]
            and all(v in ("-I","-S","-B","-u") for v in args[1:args.index(str(entry))])
            and birth(pid)==started,"unexpected lock holder")
    return Owner(pid,uid,started,str(executable),str(entry))


def stop_legacy(lock, entry, expected, inode, timeout=30, *, inspect=owner):
    require(expected.uid==os.getuid() and expected.pid>1 and expected.pid!=os.getpid(),"invalid legacy identity")
    with contextlib.closing(select.kqueue()) as kq:
        event = select.kevent(expected.pid,filter=select.KQ_FILTER_PROC,flags=select.KQ_EV_ADD|select.KQ_EV_ONESHOT,
                              fflags=select.KQ_NOTE_EXIT)
        kq.control([event],0,0)
        require(lock_inode(lock)==tuple(inode) and inspect(lock,entry)==expected,"identity changed before stop")
        os.kill(expected.pid,signal.SIGTERM)
        require(kq.control(None,1,timeout),"old owner did not exit; no escalation")
    with claim(lock,inode):
        pass


def rollback_allowed(db):
    if not db.exists():
        return False
    require(db.resolve(strict=True)==db,"unsafe state database")
    with contextlib.closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as conn:
        return not conn.execute("""SELECT 1 FROM outbox WHERE state IN
            ('SENDING','UNKNOWN','ACCEPTED','RECONCILED') OR accepted_ms IS NOT NULL OR echo_msg IS NOT NULL
            OR EXISTS(SELECT 1 FROM attempts a WHERE a.out_id=outbox.out_id AND a.outcome IN
                      ('SENDING','UNKNOWN','ACCEPTED','RECONCILED')) LIMIT 1""").fetchone()


def backup(loc, current, inode):
    folder = loc.data/("cutover-"+uuid.uuid4().hex)
    directory(folder)
    hashes = {}
    for label,path in (("entry",loc.legacy),("state",loc.state),("policy",loc.policy),
                       ("agent",loc.plist),("config",loc.runtime/"wxremote.json")):
        raw = read(path)
        atomic(folder/label,raw)
        hashes[label] = digest(raw)
    record = dict(folder=folder.name,started=int(time.time()),owner=vars(current),
                  mode=stat.S_IMODE(loc.legacy.stat().st_mode),inode=inode,hashes=hashes)
    atomic(loc.data/"handover.json",serialized(record))
    return folder,record

def history(loc):
    record = read_private(loc.data/"handover.json")
    folder = loc.data/record["folder"]
    require(folder.parent==loc.data and folder.name.startswith("cutover-"),"invalid cutover folder")
    for label in ("entry","state","policy","agent","config"):
        require(digest(read(folder/label))==record["hashes"][label],"backup changed")
    return folder,record


def watch_for(folder, predicate, timeout=15):
    """One deadline, recheck only after directory mutations."""
    fd = os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        with contextlib.closing(select.kqueue()) as queue:
            queue.control([select.kevent(fd,filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD|select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE|select.KQ_NOTE_RENAME|select.KQ_NOTE_DELETE)],0,0)
            end = time.monotonic()+timeout
            while not predicate():
                remaining = end-time.monotonic()
                require(remaining>0 and queue.control(None,1,remaining),"event deadline expired")
    finally:
        os.close(fd)


def bootout(loc):
    if loaded():
        invoke("/bin/launchctl","bootout",loc.job,timeout=45)
        require(not loaded(),"job still loaded")


def bootstrap(loc, mode):
    current = read(loc.plist)
    require(current in (loc.agent("preflight-only"),loc.agent("run")),"agent changed")
    atomic(loc.plist,loc.agent(mode),before=digest(current))
    invoke("/bin/launchctl","bootstrap",f"gui/{os.getuid()}",loc.plist)


def precheck(loc):
    require(not os.path.lexists(loc.runtime/"active.json") and not os.path.lexists(loc.data/"handover.json"),
            "existing cutover requires review")
    require(read(loc.plist)==loc.agent("preflight-only"),"expected preflight agent")
    settings = read_private(loc.runtime/"wxremote.json")
    cfg_owner = settings.get("account_id") or (settings["channels"][0] if settings.get("channels") else "")
    require(bool(cfg_owner) and settings["channels"]==[cfg_owner] and settings["send_enabled"] is False and
            server_id(settings["anchor_svr"]) and type(settings["anchor_time"]) is int and
            0<settings["anchor_time"]<=time.time() and Path(settings["workspace"]).is_absolute()
            and Path(settings["workspace"]).is_dir(),"configure the verified account anchor and workspace")
    snapshot = loc.runtime/"launcher-health.json"
    previous = read_private(snapshot)["launch_id"] if snapshot.exists() else None
    if loaded():
        invoke("/bin/launchctl","kickstart",loc.job)
    else:
        bootstrap(loc,"preflight-only")
    watch_for(loc.runtime,lambda:snapshot.exists() and read_private(snapshot)["launch_id"]!=previous,35)
    report = read_private(snapshot)
    require(loaded() and report.get("agent") is True and report.get("access")=="ok"
            and report.get("watcher")=="kqueue+fsevents" and not report.get("last_error")
            and 0<=time.time()-report["checked_at"]<60,"LaunchAgent preflight failed")
    require(not decode(invoke(loc.binary,"check-identity"))["last_error"],"account proof missing")


def status(loc):
    return asyncio.run(health(loc.runtime))


def start_new(loc, inode, standby):
    sock = loc.runtime/"control.sock"
    require(not os.path.lexists(sock),"stale or active control endpoint")
    bootstrap(loc,"run")
    watch_for(loc.runtime,sock.exists,35)
    response = asyncio.run(control(loc.runtime,"await-baseline"))
    live = status(loc)
    require(response.get("baseline") and live["loaded"] and live["lock_owned"] and live["running"]
            and live["identity"]=="verified" and live["watcher"]=="kqueue+fsevents"
            and live.get("standby") is standby and lock_inode(loc.runtime/"bridge.lock")==tuple(inode)
            and (standby or live["ready"]),"new owner not ready")
    return live


def stop_new(loc, inode):
    if os.path.lexists(loc.runtime/"control.sock"):
        current = status(loc)
        require(current["lock_owned"] and current["running"],"cannot identify the new bridge")
        asyncio.run(control(loc.runtime,"disable"))
        watch_for(loc.runtime,lambda:not os.path.lexists(loc.runtime/"control.sock"),40)
    bootout(loc)
    with claim(loc.runtime/"bridge.lock",inode):
        pass


def replacement(loc):
    return ("#!/bin/bash\nexec "+shlex.quote(str(loc.home/".local/bin/wxremote"))+" run --foreground\n").encode()


def stage(loc, args):
    require(args.old_pid and args.idle and args.autostart_off,
            "confirm legacy PID, idle window and disabled legacy autostart")
    precheck(loc)
    lock = loc.runtime/"bridge.lock"
    inode = lock_inode(lock)
    current = owner(lock,loc.legacy)
    require(current.pid==args.old_pid,"old PID changed")
    folder,record = backup(loc,current,inode)
    bootout(loc)  # the preflight job has never had the bridge lock
    require(digest(read(loc.legacy))==record["hashes"]["entry"],"legacy entry changed")
    stop_legacy(lock,loc.legacy,current,inode)
    with claim(lock,inode):
        atomic(folder/"state.final",read(loc.state))
        require(read(loc.policy)==read(folder/"policy"),"legacy policy restoration still in progress")
    start_new(loc,inode,True)
    review = asyncio.run(control(loc.runtime,"reconcile",review_only=True,
                                 since=record["started"],until=int(time.time())))
    require(review.get("review_only"),"review failed")
    print(json.dumps(dict(review=review,since=record["started"],state="standby")))


def activate(loc,args):
    require(args.reviewed and args.isolation_verified,"confirm handover review and execution isolation")
    folder,record = history(loc)
    inode = record["inode"]
    settings = read_private(loc.runtime/"wxremote.json")
    require(read(loc.runtime/"wxremote.json")==read(folder/"config"),"settings changed")
    live = status(loc)
    require(live["loaded"] and live.get("standby") and live["identity"]=="verified" and live["lock_owned"]
            and lock_inode(loc.runtime/"bridge.lock")==tuple(inode),"no verified standby")
    require(digest(read(loc.legacy))==record["hashes"]["entry"],"legacy entry changed")
    cfg_owner = settings.get("account_id") or (settings["channels"][0] if settings.get("channels") else OWNER)
    apply_policy(loc.policy,folder/"policy",args.authorize_policy,owner=cfg_owner)
    check = asyncio.run(control(loc.runtime,"validate-cutover"))
    require(check.get("verified") and check.get("launch_id")==live["launch_id"],"dry-run failed")
    stop_new(loc,inode)
    marker = loc.runtime/"active.json"
    with claim(loc.runtime/"bridge.lock",inode):
        require(read(loc.policy)==read(folder/("policy.intended" if args.authorize_policy else "policy")),
                "policy changed after dry-run")
        atomic(marker,serialized(dict(workspace=str(Path(settings["workspace"]).resolve()),
                                      anchor_svr=settings["anchor_svr"],anchor_time=settings["anchor_time"],
                                      supervised_v1=(settings.get("supervised_v1") is True),
                                      review_through=int(time.time()),isolated=True)))
    try:
        start_new(loc,inode,False)
        atomic(loc.legacy,replacement(loc),before=record["hashes"]["entry"],mode=0o700)
    except BaseException:
        marker.unlink(missing_ok=True)
        stop_new(loc,inode)
        raise


def rollback(loc,args):
    folder,record = history(loc)
    stop_new(loc,record["inode"])
    with claim(loc.runtime/"bridge.lock",record["inode"]):
        (loc.runtime/"active.json").unlink(missing_ok=True)
        restore_policy(loc.policy,folder/"policy")
        current = read(loc.plist)
        require(current in (loc.agent("run"),loc.agent("preflight-only")),"external agent change")
        atomic(loc.plist,read(folder/"agent"),before=digest(current))
        require(rollback_allowed(loc.runtime/"state.sqlite3"),
                "possible AG output; keep both stopped and review both channels")
        require(args.reviewed,"review the handover window before restoring the old entry")
        if read(loc.legacy)!=read(folder/"entry"):
            atomic(loc.legacy,read(folder/"entry"),before=digest(replacement(loc)),mode=record["mode"])
        (loc.data/"handover.json").rename(folder/"completed.json")
    print("Restored files only. Legacy startup remains disabled.")


def uninstall(loc):
    if (loc.data/"handover.json").exists():
        folder,record = history(loc)
        stop_new(loc,record["inode"])
        with claim(loc.runtime/"bridge.lock",record["inode"]):
            (loc.runtime/"active.json").unlink(missing_ok=True)
            if loc.legacy.exists() and read(loc.legacy)==replacement(loc):
                loc.legacy.unlink()
            (loc.data/"handover.json").rename(folder/"uninstalled.json")
    else:
        bootout(loc)
    remove_files(loc)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action",choices=["install","cutover","uninstall"])
    for flag in ("dry-run","with-global-config","authorize-policy","idle","autostart-off",
                 "reviewed","isolation-verified"):
        parser.add_argument("--"+flag,action="store_true")
    parser.add_argument("--old-pid",type=int)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--rollback",action="store_true")
    operation.add_argument("--activate",action="store_true")
    args = parser.parse_args()
    loc = Location(Path.home())
    if args.dry_run:
        plan = dict(install="verify signed bundle, stage app, CLI and preflight-only LaunchAgent",
                    cutover="verify launch identity, backup, verified TERM, same-inode standby, review",
                    uninstall="bootout verified job, remove owned files, retain state")[args.action]
        if args.rollback:
            plan = "stop new owner, check output history, compare policy, restore files only"
        elif args.activate:
            plan = "check reviewed standby, policy, dry-run, controlled activation"
        print(json.dumps(dict(action=args.action,dry_run=True,plan=plan,global_config=args.with_global_config,
                              writes=0,signals=0,starts=0)))
        return
    require(not os.environ.get("WXREMOTE_TEST_ONLY"),"live deployment disabled in tests")
    require(loc.home.is_absolute() and loc.home.resolve()==loc.home,"noncanonical HOME")
    directory(loc.data)
    with os.fdopen(os.open(loc.data/"deploy.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"r+b") as lease:
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.action=="install":
            require(not loaded(),"agent already loaded")
            install_files(loc,args.with_global_config)
            return
        check_install(loc)
        if args.action=="uninstall":
            uninstall(loc)
        elif args.rollback:
            rollback(loc,args)
        elif args.activate:
            activate(loc,args)
        else:
            stage(loc,args)


if __name__=="__main__":
    os.umask(0o077)
    try:
        main()
    except (OSError,ValueError,TypeError,KeyError,Blocked,asyncio.TimeoutError,
            sqlite3.Error,subprocess.SubprocessError) as error:
        print(str(error) if isinstance(error,Blocked) else "Stopped: "+type(error).__name__,file=sys.stderr)
        sys.exit(1)
