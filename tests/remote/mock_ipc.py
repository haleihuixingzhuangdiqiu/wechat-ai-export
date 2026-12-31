"""No access to an installed client. Both adapters speak actual HTTP over streams."""
import asyncio
import base64
import errno
import hashlib
import io
import json
import os
import secrets
import socket
import sys
import tempfile
import time
import wave
import zipfile
from collections import Counter, defaultdict, deque
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
from remote.daemon import Bridge
from remote.agy_runner import Runner
from remote.event_source import Watch
from remote.identity import Identity, OWNER, Unverified
from remote.media import Media, SILK, check_wav
from remote.store import Store, exclusive
from remote.wechat_client import Client, discover

VERSION = "4.2.1 (270691)"
BIN = BASE/"build/remote/wxremote-watch"


def message(sid, text="检查本地测试", when=None, **extra):
    row = dict(index=1, local_id=int(sid) % 100000000 or 1, svr_id=str(sid),
               sort_seq=9223372036854775000, create_time=when if when is not None else int(time.time()),
               create_time_iso="2026-12-29T22:00:00+0800", type=1, sub_type=0, status=2,
               is_self=True, sender_id=OWNER, sender_name="Owner", real_sender_id=1,
               text=text, raw_content=text)
    row.update(extra)
    return row


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    tmp.replace(path)


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


def pcm(samples=16000):
    buf = io.BytesIO()
    with wave.open(buf,"wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(bytes(samples*2))
    return buf.getvalue()


def silk():
    return b"\x02"+SILK+b"\x01\x00x"*50+b"\xff\xff"


def voice_fixture(root, extra):
    if not root["query"]["include_media"]:
        return
    for row in root["messages"]:
        if row["type"] == 34:
            att = dict(kind="voice",source_status="ok",transcript_status="skipped_by_option")
            for kind,ext,data in [("original","silk",silk()),("viewable","wav",pcm())]:
                name = "attachments/voice/"+row["svr_id"]+"."+ext
                extra[name] = data
                att[kind+"_path"] = name
                att[kind+"_bytes"] = len(data)
                att[kind+"_sha256"] = hashlib.sha256(data).hexdigest()
            row["attachments"] = [att]


def recognized(path):
    check_wav(path.read_bytes(),16000)
    return {"status":"ok","final":True,"text":"/cancel"}


class BoundRunner(Runner):
    """Only the test host, never the business request, can mint a channel."""
    async def run(self, cwd, conversation, prompt, cancel, hooks):
        if prompt not in ("socket-ask","socket-handoff","socket-drop"):
            return await super().run(cwd,conversation,prompt,cancel,hooks)
        with await hooks.owner.bridge.ask.channel(hooks) as channel:
            return await super().run(cwd,conversation,prompt,cancel,hooks,fixture_fd=channel.fileno())


class Mock:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.root = Path(self.temp.name).resolve()
        self.message_dir = self.root/f"{OWNER}_0000/db_storage/message"
        self.service = self.root/"service"
        self.stage = self.root/"wxheadless_exports"
        self.runtime = self.root/"run"
        for p in (self.service, self.stage, self.message_dir, self.root/"wxheadless_uploads"):
            p.mkdir(parents=True, mode=0o700)
        self.wal = self.message_dir/"message_0.db-wal"
        self.wal.write_bytes(b"abc")
        self.state = self.service/"server.json"
        self.policy_file = self.service/"send_allowlist.json"
        write_json(self.policy_file, dict(enabled=True, allowlist=[OWNER], min_interval_seconds=1,
                                          max_per_minute=20))
        self.anchor = message("9007199254740993", when=int(time.time())-180)
        self.identity = Identity(self.message_dir, self.anchor["svr_id"], self.anchor["create_time"])
        self.rows = [self.anchor]
        self.counts, self.trace = Counter(), []
        self.sent, self.errors = [], []
        self.media_sent, self.voice_queries = [], []
        self.plans = defaultdict(deque)
        self.servers, self.handlers = [], set()
        self.logged_in = self.proof = self.guards = True
        self.early = self.delay = 0
        self.limit_calls = deque()
        self.clock = time.monotonic
        self.echo = True
        self.tamper = None
        self.store = self.task = self.lock = None
        self.transport = None
        self.generation = 0

    async def start(self, force_pair=False, upload=False):
        self.generation += 1
        self.changed = asyncio.Event()
        if not force_pair and self.transport != "socketpair":
            try:
                listener = await asyncio.start_server(self.handle, "127.0.0.1", 0)
                self.servers.append(listener)
                self.transport = "127.0.0.1"
                port = listener.sockets[0].getsockname()[1]
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EACCES):
                    raise
                force_pair = True
        if force_pair or self.transport == "socketpair":
            self.transport, port = "socketpair", 32100+self.generation
        self.meta = dict(host="127.0.0.1", pid=os.getpid(), port=port, ready=True,
                         started_at=int(time.time()), token=secrets.token_hex(32),
                         staging_dir=str(self.stage), wechat_version=VERSION)
        if upload:
            self.meta["upload_dir"] = str(self.root/"wxheadless_uploads")
        write_json(self.state, self.meta)

    def process(self, pid, started):
        if (pid, started) != (os.getpid(), self.meta["started_at"]):
            raise Unverified("not mock pid")

    def factory(self):
        service = discover(self.service, VERSION, self.process, self.root)
        return Client(service, self.identity, self.connect)

    async def connect(self, service):
        if (service.port != self.meta["port"] or service.token != self.meta["token"]
                or service.staging != self.stage):
            raise Unverified("non-fixture connection")
        if self.transport == "127.0.0.1":
            return await asyncio.open_connection("127.0.0.1", service.port)
        a, b = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=a)
        task = asyncio.create_task(self.handle(reader, writer))
        self.handlers.add(task)
        task.add_done_callback(self.handlers.discard)
        return await asyncio.open_connection(sock=b)

    def push(self, row):
        self.rows.append(row)
        with self.wal.open("r+b") as f:
            f.write(os.urandom(3))

    def export(self, body):
        if (body["chat_id"] != OWNER or body["last"]
                or any(body[k] for k in ("transcribe_voice","transcribe_video"))
                or (body["download_missing_media"]
                    and not (body["include_media"] and body["until"] - body["since"] <= 2))):
            raise AssertionError("out of fixture scope")
        if body["include_media"]:
            self.voice_queries.append(body)
        rows = [r.copy() for r in self.rows if body["since"] <= r["create_time"] <= body["until"]]
        rows = sorted(rows, key=lambda r: (r["create_time"],r["sort_seq"],r["local_id"]))[:body["limit"]]
        for i, row in enumerate(rows, 1):
            row["index"] = i
        job = time.strftime("%Y%m%d_%H%M%S_") + secrets.token_hex(4)
        path = self.stage/f"wechat_ai_{job}.zip"
        stats = dict(message_count=len(rows), media_total=0, media_exported=0, media_unavailable=0,
                     voice_count=0, voice_transcribed=0, video_count=0, video_transcribed=0,
                     first_message_time=rows[0]["create_time"] if rows else 0,
                     last_message_time=rows[-1]["create_time"] if rows else 0)
        common = dict(schema_version=1, format="wechat-headless-ai-export", job_id=job, stats=stats,
                      exported_at="2026-12-29T22:00:00+0800",
                      conversation=dict(id=OWNER, display_name="Owner", is_chatroom=False),
                      unavailable_attachments=[a for r in rows for a in r.get("attachments", [])
                                               if "error" in a])
        root = dict(common, query={k:v for k,v in body.items() if k not in
                    ("chat_id","speech_locale","per_media_timeout_ms")}, messages=rows)
        extra = {}
        if self.tamper:
            self.tamper(root, extra)
        entries = {"messages.json": encoded(root), "messages.md": b"mock",
                   "messages.jsonl": b"".join(encoded(r)+b"\n" for r in rows), **extra}
        manifest = dict(common, wechat_version=VERSION, files=[
            dict(path=name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            for name,data in entries.items()])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
            z.writestr("manifest.json", encoded(manifest))
        data = buf.getvalue()
        path.write_bytes(data)
        return dict(ok=True, job_id=job, zip_path=str(path), zip_bytes=len(data),
                    zip_sha256=hashlib.sha256(data).hexdigest(), chat_id=OWNER, chat_display_name="Owner",
                    elapsed_seconds=0.01, **stats)

    async def reply(self, path, body):
        plan = self.plans[path].popleft() if self.plans[path] else None
        if isinstance(plan, tuple):
            return plan
        if path == "status":
            if self.delay:
                await asyncio.sleep(self.delay)
            obj = dict(ok=True, pid=os.getpid(), ready=True, logged_in=self.logged_in,
                       wechat_version=VERSION, wechat_guards_ok=self.guards, staging_dir=str(self.stage),
                       send_enabled=True, send_allowlist_count=1, send_policy_file=str(self.policy_file),
                       wxgf_decoder_ready=False, silk_decoder_ready=True, error="")
            if self.proof:
                obj.update(account_id=OWNER, account_epoch="mock-only")
            return 200, obj
        if path == "export":
            response = self.export(body)
            if plan == "corrupt":
                response["zip_sha256"] = "0"*64
            return 200, response
        if path == "cleanup":
            f = self.stage/body["filename"]
            assert f.parent == self.stage and f.name.startswith("wechat_ai_")
            if plan != "orphan":
                f.unlink()
            return 200, {"ok": True}
        assert path in ("send","send-media","send-voice") and body["chat_id"] == OWNER and body["dry_run"] is False
        now = self.clock()
        while self.limit_calls and now-self.limit_calls[0] >= 60:
            self.limit_calls.popleft()
        if self.limit_calls and now-self.limit_calls[-1] < 1:
            return 429, dict(ok=False, error="rate_limited_per_chat", retry_after_seconds=1)
        if len(self.limit_calls) >= 20:
            return 429, dict(ok=False, error="rate_limited_global_per_minute",
                             retry_after_seconds=60-int(now-self.limit_calls[0]))
        if path != "send":
            if path == "send-media":
                staged = Path(body["staged_path"])
                assert staged.parent.parent == self.root/"wxheadless_uploads"
                assert not staged.is_symlink() and staged.stat().st_mode & 0o777 == 0o600
                assert staged.parent.stat().st_mode & 0o777 == 0o700
                fields = dict(kind=body["kind"],media_bytes=staged.stat().st_size)
            else:
                fields = dict(voice_bytes=len(base64.b64decode(body["voice_silk_base64"])),
                              duration_ms=body["duration_ms"])
            self.media_sent.append(body)
            self.limit_calls.append(self.clock())
            if plan == "drop":
                return None
            return 200, dict(ok=True, dry_run=False, sent=True, chat_id=OWNER, sent_at=int(time.time()), **fields)
        text = body["text"]
        assert text.startswith("[AG] ") and len(text.encode()) <= 4000
        self.sent.append(text)
        if self.echo:
            self.push(message(8100000000000000000+len(self.sent), text))
        if self.early:
            await asyncio.sleep(self.early)
        self.limit_calls.append(self.clock())
        if plan == "drop":
            return None
        return 200, dict(ok=True, dry_run=False, sent=True, chat_id=OWNER, chat_display_name="Owner",
                         text_bytes=len(text.encode()), sent_at=int(time.time()))

    async def handle(self, reader, writer):
        self.handlers.add(asyncio.current_task())
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode()
            first, *lines = header.split("\r\n")
            fields = dict(line.split(": ", 1) for line in lines if line)
            method, target, _ = first.split()
            assert fields["Authorization"] == "Bearer "+self.meta["token"]
            path = target.split("/")[-1]
            assert target == "/v1/"+path and method == ("GET" if path=="status" else "POST")
            data = await reader.readexactly(int(fields["Content-Length"]))
            body = json.loads(data) if data else None
            self.counts[path] += 1
            self.trace.append(path)
            self.changed.set()
            response = await self.reply(path, body)
            if response is not None:
                status, result = response
                raw = encoded(result)
                writer.write(f"HTTP/1.1 {status} mock\r\nContent-Length: {len(raw)}\r\n\r\n".encode()+raw)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            writer.close()
            self.handlers.discard(asyncio.current_task())

    async def run(self, binary=BIN, watch=None, *, runner=None, media_options=None, stall=300, tool_limit=None):
        self.lock = exclusive(self.runtime)
        self.lock.__enter__()
        self.store = Store(self.runtime, self.identity, self.root)
        self.bridge = Bridge(self.store, watch or Watch(binary, self.message_dir, self.service),
                             self.factory, lambda: json.loads(self.policy_file.read_text()), True,
                             runner=runner, media=Media(self.store, **(media_options or {})) if runner else None,
                             stall=stall,tool_limit=tool_limit)
        self.task = asyncio.create_task(self.bridge.run())

    async def until(self, predicate, timeout=4):
        async def wait():
            while not predicate():
                if self.task.done():
                    await self.task
                    raise AssertionError("daemon exited")
                self.bridge.changed.clear()
                await self.bridge.changed.wait()
        await asyncio.wait_for(wait(), timeout)

    async def stop_bridge(self):
        try:
            if self.task:
                self.bridge.stop.set()
                await self.task
        finally:
            if self.store:
                self.store.close()
            if self.lock:
                self.lock.__exit__(None, None, None)
            self.task = self.store = self.lock = None

    async def close(self):
        try:
            await self.stop_bridge()
        finally:
            for server in self.servers:
                server.close()
                await server.wait_closed()
            active = list(self.handlers)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            self.temp.cleanup()
        if self.errors:
            raise self.errors[0]

class Ledger:
    """Synchronous store fixture shared by protocol and outbox cases."""
    def setUp(self):
        self.m = Mock()
        self.now = (int(time.time())+1)*1000
        self.store = Store(self.m.runtime, self.m.identity, self.m.root)
        self.db = self.store.db
        self.box = self.store.outbox
        self.store.set_auth("ONLINE","e")
        self.store.ingest([message(9, when=self.now//1000-20)], self.now//1000-10,
                          self.now-10000, "e", baseline=self.now//1000-10)

    def tearDown(self):
        self.store.close()
        self.m.temp.cleanup()

    def ingest(self, *rows, offset=0, recovery=False):
        now = self.now+offset
        return self.store.ingest(rows, now//1000, now, "e", recovery=recovery)

    def first(self, table):
        return self.db.execute("SELECT * FROM "+table+" ORDER BY rowid LIMIT 1").fetchone()

    def count(self, table):
        return self.db.execute("SELECT count(*) FROM "+table).fetchone()[0]
