"""Private signed-launcher transport. No filesystem API for the WeChat container."""
import asyncio
import hashlib
import io
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from .ask_server import peer
from .event_source import Frames
from .health import BINARY, RUNTIME
from .identity import Identity, OWNER, Unverified, integer
from .wechat_client import Client, IPCError, MiB, Saturated, decode, read_archive, valid_name


class Broker:
    def __init__(self):
        self.connection = socket.socket(fileno=1)
        peer(self.connection)
        if self.connection.getsockopt(0,2)!=os.getppid() or os.environ.get("WXREMOTE_TEST_ONLY"):
            raise Unverified("untrusted host")
        self.connection.settimeout(95)
        self.stream = self.connection.makefile("rb")
        self.mutex = asyncio.Lock()
        self.policy = {}
        self.policy_dirty = False
        self.policy_version = 0
        self.policy_task = self.policy_changed = None
        self.binding = None
        self.events_reader = None

    def exchange(self, op, fields, cancelled, deadline):
        raw = json.dumps(dict(fields,op=op),ensure_ascii=False).encode()+b"\n"
        if len(raw)>32768:
            raise ValueError("oversize native request")
        if cancelled.is_set() or time.monotonic() >= deadline:
            raise asyncio.TimeoutError()
        self.connection.sendall(raw)
        frame = decode(self.stream.readline(65536))
        size = integer(frame["length"])
        if size>128*MiB or size and op!="export":
            raise Unverified("unexpected native blob")
        buf = self.stream.read(size)
        if len(buf)!=size:
            raise EOFError()
        obj = frame["data"]
        if "code" in obj:
            raise IPCError(obj["code"],obj)
        failure = obj.get("failure")
        if failure=="missing":
            raise FileNotFoundError()
        if failure in ("tcc_blocked","permission_denied"):
            raise PermissionError(1 if failure=="tcc_blocked" else 13,"host access denied")
        if failure=="changed":
            raise Unverified("service changed")
        if failure:
            raise OSError("broker unavailable")
        return obj,buf

    async def request(self, op, timeout, **fields):
        deadline = time.monotonic()+timeout
        cancelled = threading.Event()

        async def serialized():
            # Wait outside the executor. After the write, keep exclusive ownership
            # until the matching response is drained even if the caller times out.
            async with self.mutex:
                if cancelled.is_set() or time.monotonic() >= deadline:
                    raise asyncio.TimeoutError()
                return await asyncio.to_thread(self.exchange,op,fields,cancelled,deadline)

        worker = asyncio.create_task(serialized())
        try:
            return await asyncio.wait_for(asyncio.shield(worker),timeout)
        finally:
            cancelled.set()
            worker.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    def invalidate_policy(self):
        self.policy_version += 1
        self.policy_dirty = True
        self.policy = {}
        if self.policy_task is None:
            self.policy_task = asyncio.create_task(self._read_policy())
        if self.policy_changed:
            self.policy_changed()

    async def _read_policy(self):
        try:
            while self.policy_dirty:
                # A dirty notification has no caller deadline. Coalesce all
                # changes while waiting, then read once on the next lock grant.
                async with self.mutex:
                    version = self.policy_version
                    try:
                        policy,_ = await asyncio.to_thread(self.exchange,"policy",{},
                                                            threading.Event(),time.monotonic()+3)
                    except (OSError,ValueError,EOFError,IPCError,asyncio.TimeoutError):
                        if version != self.policy_version:
                            continue
                        return
                    if version == self.policy_version:
                        self.policy, self.policy_dirty = policy, False
        finally:
            self.policy_task = None
            if self.policy_changed:
                self.policy_changed()

    async def refresh_policy(self, timeout=3):
        if self.policy_task is None:
            self.invalidate_policy()
        try:
            await asyncio.wait_for(asyncio.shield(self.policy_task),timeout)
        except asyncio.TimeoutError:
            return False
        return not self.policy_dirty

    async def events(self):
        reader = asyncio.StreamReader(limit=4096)
        self.events_reader,_ = await asyncio.get_running_loop().connect_read_pipe(
            lambda:asyncio.StreamReaderProtocol(reader),sys.stdin.buffer)
        decoder = Frames()
        while True:
            line = await reader.readline()
            if not line:
                yield "error","all","watch_stopped"
                return
            event = decoder.feed(line)
            if event[1]=="policy":
                self.invalidate_policy()
            if event[1]=="all" or event[1]=="server":
                self.binding = None
            yield event

    async def close(self):
        self.policy_changed = None
        if self.policy_task:
            self.policy_task.cancel()
            await asyncio.gather(self.policy_task,return_exceptions=True)
        if self.events_reader:
            self.events_reader.close()
        self.stream.close()
        self.connection.close()


class BoundIdentity(Identity):
    def directory(self):
        if not self.broker.binding:
            raise Unverified("missing native binding")
        return self.broker.binding


class NativeClient(Client):
    def __init__(self, broker, identity):
        self.service = SimpleNamespace(epoch=None, upload=None)
        self.broker, self.identity = broker,identity
        self.cleanup_failures = set()

    async def status(self,timeout=7):
        version = self.broker.policy_version
        response,_ = await self.broker.request("status",timeout)
        self.service.epoch = response["epoch"]
        self.broker.binding = response["binding"]
        if version == self.broker.policy_version and not self.broker.policy_dirty:
            self.broker.policy = response["policy"]
        return response

    async def request(self,path,payload,timeout):
        if path!="send" or payload["chat_id"]!=self.identity.chat:
            raise Unverified("unapproved operation")
        response,_ = await self.broker.request(path,timeout,epoch=self.service.epoch,
                                                 text=payload["text"],dry_run=payload["dry_run"])
        return response

    async def dry_run(self):
        text = "[AG] 发送权限检查"
        reply = await self.request("send",dict(chat_id=self.identity.chat,text=text,dry_run=True),30)
        if (reply.get("chat_id")!=self.identity.chat or reply.get("dry_run") is not True or reply.get("sent") is not False
                or reply.get("text_bytes")!=len(text.encode())):
            raise Unverified("no dry-run receipt")

    async def export(self,lo,hi,limit,*,voice=None,download_missing=False):
        query = dict(since=max(0,lo-1),until=hi+1,last=0,limit=limit,include_media=voice is not None,
                     download_missing_media=bool(voice is not None and download_missing),
                     transcribe_voice=False,transcribe_video=False)
        reply,blob = await self.broker.request("export",90 if voice else 10,epoch=self.service.epoch,**query)
        name = "wechat_ai_"+reply["job_id"]+".zip"
        if not valid_name(name):
            raise Unverified("invalid native job")
        try:
            if (not 0<len(blob)<=(128 if voice else 32)*MiB or integer(reply["zip_bytes"],64)!=len(blob)
                    or hashlib.sha256(blob).hexdigest()!=reply["zip_sha256"]):
                raise ValueError("invalid staged export")
            rows = await asyncio.to_thread(read_archive,io.BytesIO(blob),self.identity,reply,query,voice)
            if voice:
                return rows
            if len(rows)>=limit:
                raise Saturated()
            return [m for m in rows if lo<=m["create_time"]<=hi]
        finally:
            try:
                await self.broker.request("cleanup",3,epoch=self.service.epoch,filename=name)
            except (OSError,ValueError,EOFError,IPCError,asyncio.TimeoutError):
                self.cleanup_failures.add(name)


def installed():
    return Path.home()/BINARY


async def run_agent():
    # Only a verified packaged launcher can supply the live socket and watch pipe.
    import ctypes
    import signal
    import uuid
    from .agy_runner import Runner
    from .daemon import Bridge
    from .store import Store, exclusive
    from .wechat_client import read_private
    path = ctypes.create_string_buffer(4096)
    if (not ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(os.getppid(),path,len(path))
            or Path(os.fsdecode(path.value))!=installed() or not sys.flags.isolated):
        raise Unverified("not the installed launcher")
    broker = Broker()
    root = Path.home()/RUNTIME
    launch = str(uuid.UUID(os.environ["WXREMOTE_LAUNCH_ID"]))
    config = read_private(root/"wxremote.json")
    workspace = Path(config["workspace"]).resolve(strict=True)
    owner = config.get("account_id") or (config["channels"][0] if config.get("channels") else "")
    account_dir = config.get("account_dir") or ""
    msg = Path.home()/"Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"/account_dir/"db_storage/message"
    supervised = config.get("supervised_v1") is True
    identity = BoundIdentity(msg,config["anchor_svr"],config["anchor_time"],chat=owner,account=owner,
                             account_dir=account_dir,supervised_v1=supervised)
    object.__setattr__(identity,"broker",broker)
    if config["channels"]!=[owner] or config["send_enabled"] is not False or not workspace.is_dir():
        raise Unverified("invalid installation")
    with exclusive(root,production=True):
        store = Store(root,identity,workspace)
        sock = root/"control.sock"
        try:
            bridge = Bridge(store,broker,lambda:NativeClient(broker,identity),lambda:broker.policy,
                            runner=Runner([workspace]))
            bridge.launch_id,bridge.host = launch,broker
            broker.policy_changed = bridge.reload_policy
            bridge.standby = True
            if (root/"active.json").exists():
                active = read_private(root/"active.json")
                if (active.get("workspace")==str(workspace) and active.get("anchor_svr")==identity.anchor_svr
                        and active.get("anchor_time")==identity.anchor_time
                        and (active.get("supervised_v1",False) is identity.supervised_v1)
                        and integer(active.get("review_through"))>0
                        and active.get("isolated") is True):
                    bridge.review_through = active["review_through"]
                    bridge.standby,bridge.enabled = False,True
            if sock.is_socket() and not sock.is_symlink():
                sock.unlink()
            server = await asyncio.start_unix_server(bridge.handle_control,path=str(sock),limit=4096)
            sock.chmod(0o600)
            for sig in (signal.SIGTERM,signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(sig,bridge.stop.set)
            async with server:
                await bridge.run()
        finally:
            if sock.is_socket() and not sock.is_symlink():
                sock.unlink()
            store.close()
