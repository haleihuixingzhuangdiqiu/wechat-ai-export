"""Single-use, host-bound AF_UNIX connections for blocking business choices."""
import asyncio
import ctypes
import errno
import json
import os
import re
import secrets
import socket
import stat

from .agy_runner import process_identity
from .decisions import business, Conflict, OPEN
from .protocol import CODE
from .store import holds_lock, millis, secure_root
from .wechat_client import decode

MAX = 16384
EXITS = {"answered":0, "rejected":2, "cancelled":2, "timeout":3, "expired":3, "handoff":3,
         "unavailable":4, "unauthorized":4, "conflict":4, "uncertain":4}
ERRORS = (OSError, EOFError, ValueError, TypeError, KeyError, RecursionError, asyncio.TimeoutError)


def peer(sock):
    if sock.family != socket.AF_UNIX or sock.getsockopt(socket.SOL_SOCKET,socket.SO_TYPE)!=socket.SOCK_STREAM:
        raise PermissionError("local stream required")
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if (ctypes.CDLL(None).getpeereid(sock.fileno(),ctypes.byref(uid),ctypes.byref(gid))
            or uid.value != os.getuid()):
        raise PermissionError("foreign peer")


def encode(obj):
    data = json.dumps(obj,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()+b"\n"
    if len(data)>MAX:
        raise ValueError("frame too large")
    return data


def frame(raw):
    if not raw:
        raise EOFError()
    if len(raw)>MAX or raw[-1:]!=b"\n" or b"\n" in raw[:-1]:
        raise ValueError("invalid line")
    return decode(raw)


def envelope(obj, op):
    if type(obj.get("v")) is not int or obj["v"]!=1 or obj.get("op")!=op:
        raise ValueError("invalid protocol")
    return {k:v for k,v in obj.items() if k not in ("v","op")}


def result(status, row=None):
    reply = dict(v=1,op="result",status=status,selected=[])
    if row:
        reply.update(request_id=row["request_id"],decision_id=row["decision_id"],version=row["version"])
        if status=="answered":
            reply.update(delivery_id=row["delivery_id"],selected=json.loads(row["selected_json"]))
    return reply


async def send(writer, obj):
    writer.write(encode(obj))
    await asyncio.wait_for(writer.drain(), 2)


async def read(reader, timeout):
    return frame(await asyncio.wait_for(reader.readline(),timeout))


class AskServer:
    def __init__(self, bridge, host_limit=None, *, allow_pair=False):
        self.bridge, self.store = bridge, bridge.store
        self.ledger = bridge.store.decisions
        self.path = self.store.root/"ask.sock"
        self.host_limit, self.allow_pair = host_limit, allow_pair
        self.listener = self.inode = self.expiry = None
        self.transport = None
        self.grants, self.handlers, self.owners = {}, set(), set()
        self.closing = False

    def verify_lock(self):
        secure_root(self.store.root)
        if not holds_lock(self.store.root):
            raise PermissionError("bridge lock required")

    def remove_stale(self):
        if not os.path.lexists(self.path):
            return
        st = self.path.lstat()
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o600:
            raise PermissionError("foreign ask socket")
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
            probe.setblocking(False)
            if probe.connect_ex(str(self.path))!=errno.ECONNREFUSED:
                raise FileExistsError("ask socket still active")
        self.verify_lock()
        if not os.path.samestat(st,self.path.lstat()):
            raise PermissionError("socket changed")
        self.path.unlink()

    async def start(self):
        self.verify_lock()
        self.remove_stale()
        sock = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        try:
            # Bind synchronously with private permissions, before listen().
            old = os.umask(0o177)
            try:
                sock.bind(str(self.path))
            finally:
                os.umask(old)
        except OSError as exc:
            sock.close()
            if (exc.errno not in (errno.EPERM,errno.EACCES) or not self.allow_pair
                    or os.environ.get("WXREMOTE_TEST_ONLY")!="1"):
                raise
            self.transport = "socketpair"
        else:
            self.inode = self.path.lstat()
            self.path.chmod(0o600)
            self.listener = await asyncio.start_unix_server(self.accept,sock=sock,limit=MAX)
            self.transport = "named"
        self.sync()

    def sync(self):
        self.ledger.signal()
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        if self.closing:
            return
        now = millis()
        with self.store.transaction():
            expired = self.ledger.expire(now)
        if expired:
            self.bridge.changed.set()
            self.bridge.writable.set()
        due = self.ledger.deadline()
        if due is not None:
            self.expiry = asyncio.get_running_loop().call_later(max(0,(due-now)/1000),self.sync)

    def accept(self, reader, writer):
        if self.closing or len(self.handlers)>=32:
            writer.close()
            return
        task = asyncio.create_task(self.handle(reader,writer))
        self.handlers.add(task)
        task.add_done_callback(self.handlers.discard)

    async def channel(self, turn, *, task_expiry=None):
        """Trusted host only. Pass this connected descriptor to exactly one tool.
        The FD number conveys no identity. A private, consumed preamble binds the peer.
        """
        self.verify_lock()
        if self.closing or self.bridge.scheduler.active.get(turn.id) is not turn or turn.cancelled():
            raise PermissionError("unregistered turn")
        loop = asyncio.get_running_loop()
        if self.transport=="socketpair":
            local, client = socket.socketpair()
            reader,writer = await asyncio.open_unix_connection(sock=local,limit=MAX)
            self.accept(reader,writer)
        elif self.transport=="named":
            if not os.path.samestat(self.inode,self.path.lstat()):
                raise PermissionError("foreign endpoint")
            client = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            client.setblocking(False)
            try:
                await asyncio.wait_for(loop.sock_connect(client,str(self.path)),2)
            except BaseException:
                client.close()
                raise
        else:
            raise PermissionError("no adapter")
        nonce = secrets.token_hex(32)
        try:
            peer(client)
            # Darwin SOL_LOCAL, LOCAL_PEERPID. Never hand a grant to a replacement server.
            if client.getsockopt(0,2)!=os.getpid():
                raise PermissionError("foreign server")
            self.grants[nonce] = (turn,task_expiry)
            client.setblocking(False)
            await loop.sock_sendall(client,encode(dict(v=1,op="bind",grant=nonce)))
            client.setblocking(True)
            return client
        except BaseException:
            self.grants.pop(nonce,None)
            client.close()
            raise

    def live(self, turn):
        b = self.ledger.binding(turn.id)
        return (b and b["task_id"]==turn.task and b["state"]=="RUNNING" and not turn.cancelled()
                and self.bridge.scheduler.active.get(turn.id) is turn
                and turn.owns(b["pid"],b["start_identity"]) and process_identity(b["pid"])==b["start_identity"])

    async def handle(self, reader, writer):
        did = None
        event = asyncio.Event()
        incoming = None
        completed = False
        try:
            peer(writer.get_extra_info("socket"))
            bind = envelope(await read(reader,3),"bind")
            if set(bind)!={"grant"} or not isinstance(bind["grant"],str):
                raise PermissionError()
            grant = self.grants.pop(bind["grant"],None)
            if not grant:
                raise PermissionError()
            turn, task_expiry = grant
            request = business(envelope(await read(reader,120),"ask"))
            await asyncio.wait_for(turn.initialized_event.wait(),5)
            if not self.live(turn) or not self.bridge.scheduler.ready():
                raise PermissionError()
            with self.store.transaction():
                row = self.ledger.register(turn.id,request,millis(),host_limit=self.host_limit,
                                           task_expiry=task_expiry)
            key = row["decision_id"]
            if key in self.owners or row["state"] not in OPEN or row["route"]!="SOCKET":
                status = row["state"].lower()
                await send(writer,result(status if status in ("cancelled","expired","rejected") else "uncertain",row))
                return
            did = key
            self.owners.add(did)
            self.ledger.waiters.add(event)
            self.bridge.scheduler.notify()
            await send(writer,dict(v=1,op="pending",request_id=row["request_id"],decision_id=did,
                                   version=row["version"],expires_ms=row["expires_ms"]))
            incoming = asyncio.create_task(reader.readline())
            while True:
                event.clear()
                if incoming.done():
                    raise EOFError()
                row = self.ledger.get(did)
                if row["state"] in OPEN and row["route"]!="SOCKET":
                    raise PermissionError("lost socket route")
                if row["state"] in OPEN:
                    if not self.live(turn):
                        raise PermissionError()
                    status = self.ledger.poll_socket(did,millis(),self.bridge.scheduler.ready())
                    row = self.ledger.get(did)
                else:
                    status = None
                if status or row["state"] not in OPEN:
                    status = status or row["state"].lower()
                    if status not in EXITS:
                        status = "uncertain"
                    await send(writer,result(status,row))
                    if status=="answered":
                        raw = await asyncio.wait_for(incoming,3)
                        received = envelope(frame(raw),"received")
                        if received!={"request_id":row["request_id"],"delivery_id":row["delivery_id"]}:
                            raise ValueError("receipt mismatch")
                        if not self.ledger.received(did,row["delivery_id"],millis()):
                            raise PermissionError()
                    completed = True
                    return
                until = min(row["expires_ms"],row["wait_until_ms"])
                changed = asyncio.create_task(event.wait())
                try:
                    await asyncio.wait({changed,incoming},timeout=max(0,(until-millis())/1000),
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    changed.cancel()
        except ERRORS as exc:
            if not did:
                status = "conflict" if isinstance(exc,Conflict) else "unauthorized"
                try:
                    await send(writer,result(status))
                except ERRORS:
                    pass
        finally:
            if incoming:
                incoming.cancel()
                await asyncio.gather(incoming,return_exceptions=True)
            if did:
                self.ledger.waiters.discard(event)
                self.owners.discard(did)
                if not completed:
                    with self.store.transaction():
                        self.ledger.stop(did,"UNCERTAIN")
                self.bridge.scheduler.notify()
            writer.close()

    async def close(self):
        self.closing = True
        if self.expiry:
            self.expiry.cancel()
        if self.listener:
            self.listener.close()
            await self.listener.wait_closed()
        for task in self.handlers:
            task.cancel()
        await asyncio.gather(*self.handlers,return_exceptions=True)
        self.grants.clear()
        if self.inode and os.path.lexists(self.path):
            self.verify_lock()
            if os.path.samestat(self.inode,self.path.lstat()):
                self.path.unlink()

async def ask(obj):
    """An inherited socket is a capability, never use environment-supplied task IDs."""
    try:
        data = business(obj)
    except ERRORS:
        return result("conflict")
    raw = os.environ.pop("WX_ASK_FD","")
    if not re.fullmatch(r"[1-9][0-9]{0,6}",raw) or int(raw)<3:
        return result("unauthorized")
    writer = sock = None
    pending = False
    try:
        sock = socket.socket(fileno=int(raw))
        peer(sock)
        reader,writer = await asyncio.open_unix_connection(sock=sock,limit=MAX)
        await send(writer,dict(v=1,op="ask",**data))
        first = await read(reader,8)
        if first.get("op")=="result":
            envelope(first,"result")
            if first.get("status") not in EXITS or first["status"]=="answered" or first.get("selected")!=[]:
                raise ValueError("unexpected result")
            return first
        tmp = envelope(first,"pending")
        if (set(tmp)!={"request_id","decision_id","version","expires_ms"}
                or tmp["request_id"]!=data["request_id"] or type(tmp["expires_ms"]) is not int
                or type(tmp["version"]) is not int or tmp["version"]<1
                or not re.fullmatch("A"+CODE,tmp["decision_id"])):
            raise ValueError("unexpected pending")
        pending = True
        reply = await read(reader,min(120,data["timeout_seconds"])+5)
        r = envelope(reply,"result")
        if (r.get("status") not in EXITS or not isinstance(r.get("selected"),list)
                or any(tmp[k]!=r[k] for k in ("request_id","decision_id","version"))
                or type(r["version"]) is not int):
            raise ValueError("invalid reply")
        common = {"request_id","decision_id","version","status","selected"}
        if r["status"]=="answered":
            ids = r["selected"]
            allow = {o["id"] for o in data["options"] if not o.get("reject")}
            if (set(r)!=common|{"delivery_id"} or not re.fullmatch("[a-f0-9]{32}",r["delivery_id"])
                    or not ids or not set(ids)<=allow or len(ids)!=len(set(ids))
                    or len(ids)>1 and not data["multiple"]):
                raise ValueError("invalid selection")
            await send(writer,dict(v=1,op="received",request_id=data["request_id"],delivery_id=r["delivery_id"]))
            if await asyncio.wait_for(reader.read(1),3):
                raise ValueError("unexpected frame")
        elif set(r)!=common or r["selected"]:
            raise ValueError("unexpected selection")
        return reply
    except ERRORS:
        return result("uncertain" if pending else "unavailable")
    finally:
        if writer:
            writer.close()
        elif sock:
            sock.close()
