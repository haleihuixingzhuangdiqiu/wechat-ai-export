"""Bounded, direct loopback transport. No proxies, redirects or implicit retries."""
import asyncio
import hashlib
import json
import os
import re
import stat
import subprocess
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Optional

from .identity import Unverified, integer, private_dir, validate_record
from .protocol import verify_envelope

MiB = 1024 * 1024


def _unique(items):
    d = dict(items)
    if len(d) != len(items):
        raise ValueError("duplicate JSON key")
    return d


def decode(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError("object required")
    return obj


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or st.st_mode & 0o077 or not 0 < st.st_size <= 65536):
            raise Unverified("insecure metadata")
        raw = f.read(65537)
        if len(raw) != st.st_size:
            raise Unverified("metadata changed")
        return decode(raw)


def wechat_process(pid, started):
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "uid=,lstart=,comm="],
        env={"LC_ALL": "C"}, capture_output=True, text=True, timeout=1)
    fields = result.stdout.split(None, 6)
    if (result.returncode or len(fields) != 7 or fields[0] != str(os.getuid())
            or not fields[6].strip().endswith("/WeChat.app/Contents/MacOS/WeChat")):
        raise Unverified("unexpected service process")
    launched = time.mktime(time.strptime(" ".join(fields[1:6]), "%a %b %d %H:%M:%S %Y"))
    if started < launched - 1:
        raise Unverified("stale service process")


@dataclass(frozen=True)
class Service:
    pid: int
    started: int
    port: int
    version: str
    staging: Path
    token: str = field(repr=False)
    path: Path = field(repr=False)
    upload: Optional[Path] = None

    def check_generation(self):
        obj = read_private(self.path)
        actual = tuple(obj.get(k) for k in ("pid","started_at","port","token","host","staging_dir"))
        if (actual != (self.pid,self.started,self.port,self.token,"127.0.0.1",str(self.staging))
                or obj.get("upload_dir") != (str(self.upload) if self.upload else None)):
            raise Unverified("service changed")

    @property
    def epoch(self):
        fp = hashlib.sha256(self.token.encode()).hexdigest()[:16]
        return f"{self.pid}-{self.started}-{self.port}-{fp}"


def discover(root, version, check_process=wechat_process, staging_parent=None):
    private_dir(root)
    obj = read_private(root / "server.json")
    port, pid = integer(obj.get("port"), 16), integer(obj.get("pid"))
    started = integer(obj.get("started_at"), 64)
    token = obj.get("token")
    if (obj.get("host") != "127.0.0.1" or port < 1 or pid < 1
            or not 0 < started <= time.time() + 2 or obj.get("wechat_version") != version
            or not isinstance(token, str) or not re.fullmatch("[a-f0-9]{64}", token)
            or obj.get("ready") is not True):
        raise Unverified("invalid discovery metadata")
    check_process(pid, started)
    stage = Path(obj["staging_dir"])
    if staging_parent is None:
        staging_parent = root.parents[2] / "tmp"
    if stage != staging_parent / "wxheadless_exports":
        raise Unverified("unexpected staging root")
    private_dir(stage)
    upload = None
    if "upload_dir" in obj:
        upload = staging_parent / "wxheadless_uploads"
        if obj["upload_dir"] != str(upload):
            raise Unverified("unexpected upload root")
        private_dir(upload)
    return Service(pid, started, port, version, stage, token, root/"server.json", upload)


class IPCError(Exception):
    def __init__(self, status, body):
        super().__init__(f"IPC {status}")
        self.status = status
        self.error = str(body.get("error", "")).split(":", 1)[0]
        self.retry = body.get("retry_after_seconds")


async def loopback(service):
    if os.environ.get("WXREMOTE_TEST_ONLY"):
        raise Unverified("live transport disabled in tests")
    return await asyncio.open_connection("127.0.0.1", service.port)


class Client:
    def __init__(self, service, identity, connect=loopback):
        self.service = service
        self.identity = identity
        self.connect = connect
        self.cleanup_failures = set()

    async def _exchange(self, path, payload):
        self.service.check_generation()
        reader, writer = await asyncio.wait_for(self.connect(self.service), 0.3)
        try:
            self.service.check_generation()
            method = "GET" if payload is None else "POST"
            body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
            header = (f"{method} /v1/{path} HTTP/1.1\r\nHost: 127.0.0.1:{self.service.port}\r\n"
                      f"Authorization: Bearer {self.service.token}\r\nConnection: close\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
            writer.write(header.encode() + body)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("ascii").split("\r\n")
            status = int(lines[0].split()[1])
            lengths = [int(line.split(":", 1)[1]) for line in lines
                       if line.lower().startswith("content-length:")]
            if len(lengths) != 1 or not 0 < lengths[0] <= MiB:
                raise ValueError("invalid response length")
            data = decode(await reader.readexactly(lengths[0]))
            if status != 200 or data.get("ok") is not True:
                raise IPCError(status, data)
            return data
        finally:
            writer.close()

    async def request(self, path, payload, timeout):
        return await asyncio.wait_for(self._exchange(path, payload), timeout)

    async def status(self, timeout=7):
        result = await self.request("status", None, timeout)
        if (result.get("pid") != self.service.pid or result.get("wechat_version") != self.service.version
                or result.get("staging_dir") != str(self.service.staging)
                or result.get("ready") is not True or result.get("wechat_guards_ok") is not True):
            raise Unverified("service identity mismatch")
        return result

    async def cleanup(self, path):
        if path.parent != self.service.staging or not valid_name(path.name):
            raise Unverified("foreign cleanup")
        await self.request("cleanup", {"filename": path.name}, 3)
        if os.path.lexists(path):
            raise OSError("zip cleanup incomplete")

    async def export(self, lo, hi, limit, *, voice=None, download_missing=False):
        if not 0 <= lo <= hi <= 2**32-2 or not 1 <= limit <= 50000:
            raise ValueError("invalid export range")
        query = dict(chat_id=self.identity.chat, since=max(0, lo-1), until=hi+1,
                     limit=limit, last=0, include_media=voice is not None,
                     download_missing_media=bool(voice is not None and download_missing),
                     transcribe_voice=False, transcribe_video=False, speech_locale="zh-CN",
                     per_media_timeout_ms=15000)
        reply = await self.request("export", query, 90 if voice else 10)
        path = Path(reply["zip_path"])
        job = reply.get("job_id")
        if (path.parent != self.service.staging or not valid_name(path.name)
                or path.name != f"wechat_ai_{job}.zip"):
            raise Unverified("foreign staging path")
        try:
            rows = await asyncio.to_thread(read_zip, self.identity, reply, path, query, voice)
            if voice is not None:
                return rows
            if len(rows) >= limit:
                raise Saturated()
            return [m for m in rows if lo <= m["create_time"] <= hi]
        finally:
            try:
                await self.cleanup(path)
            except (OSError, ValueError, IPCError, EOFError, asyncio.TimeoutError):
                self.cleanup_failures.add(path.name)

    async def send(self, payload, marker):
        text = payload.decode("utf-8")
        verify_envelope(text, marker)
        resp = await self.request("send", dict(chat_id=self.identity.chat, text=text, dry_run=False), 30)
        if (resp.get("sent") is not True or resp.get("dry_run") is not False
                or resp.get("chat_id") != self.identity.chat
                or type(resp.get("text_bytes")) is not int or resp["text_bytes"] != len(payload)
                or type(resp.get("sent_at")) is not int):
            raise ValueError("ambiguous send response")
        return resp

    async def send_media(self, body, size):
        voice = "voice_silk_base64" in body
        if not voice and self.service.upload is None:
            raise Unverified("no upload capability")
        resp = await self.request("send-voice" if voice else "send-media",
                                  dict(body, chat_id=self.identity.chat, dry_run=False),
                                  45 if voice else 90)
        count = "voice_bytes" if voice else "media_bytes"
        key = "duration_ms" if voice else "kind"
        if (resp.get("sent") is not True or resp.get("dry_run") is not False
                or resp.get("chat_id") != self.identity.chat or resp.get(key) != body[key]
                or type(resp.get(count)) is not int or resp[count] != size
                or type(resp.get("sent_at")) is not int):
            raise ValueError("ambiguous media receipt")
        return resp


def valid_name(name):
    return re.fullmatch(r"wechat_ai_[0-9]{8}_[0-9]{6}_[a-f0-9]{8}\.zip", name)


def read_zip(identity, reply, path, query, voice=None):
    private_dir(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or not 0 < st.st_size <= (128 if voice else 32) * MiB
                or st.st_size != integer(reply["zip_bytes"], 64)):
            raise ValueError("unsafe staged file")
        digest = hashlib.sha256()
        for block in iter(lambda: f.read(MiB), b""):
            digest.update(block)
        if digest.hexdigest() != reply.get("zip_sha256"):
            raise ValueError("corrupt export")
        f.seek(0)
        return read_archive(f, identity, reply, query, voice)


def read_archive(f, identity, reply, query, voice):
    with zipfile.ZipFile(f) as z:
        names = set()
        for item in z.infolist():
            entry = PurePosixPath(item.filename)
            if (entry.is_absolute() or ".." in entry.parts or str(entry) != item.filename
                    or "\\" in item.filename or stat.S_ISLNK(item.external_attr >> 16)
                    or item.filename in names or item.orig_filename != item.filename
                    or (entry.name == "messages.json" and len(entry.parts) != 1)):
                raise ValueError("unsafe zip entry")
            names.add(item.filename)
        if "messages.json" not in names or z.getinfo("messages.json").file_size > 16 * MiB:
            raise ValueError("invalid root messages")
        root = decode(z.read("messages.json"))
        rows = validate_export(identity, reply, root, query)
        if voice is not None:
            if len(rows) >= query["limit"] or any(root["query"].get(k) is not query[k] for k in
                    ("include_media","download_missing_media","transcribe_voice","transcribe_video")):
                raise ValueError("incomplete media export")
            return voice(z, rows)
        return rows


def validate_export(identity, reply, root, query):
    identity.conversation(reply, root)
    rows = root.get("messages")
    if (integer(root.get("schema_version")) != 1 or root.get("format") != "wechat-headless-ai-export"
            or root.get("job_id") != reply["job_id"] or not isinstance(rows, list)
            or len(rows) != integer(reply["message_count"])
            or len(rows) != integer(root["stats"]["message_count"])
            or any(root["query"].get(k) != query[k] for k in ("since", "until", "limit", "last"))):
        raise ValueError("inconsistent export")
    for row in rows:
        validate_record(row)
    return rows


class Saturated(Exception):
    """The native cap was reached before filtering the padded window."""


class Gap(Exception):
    def __init__(self, second):
        super().__init__("saturated second")
        self.second = second


async def windows(client, lo, hi, limit=512):
    """Yield only proven-complete windows, monotonically, never skip a saturated second."""
    while lo <= hi:
        end = min(hi, lo + 899)
        pending = [(lo, end, limit)]
        while pending:
            start, stop, cap = pending.pop()
            try:
                rows = await client.export(start, stop, cap)
            except Saturated:
                if stop > start:
                    mid = (start + stop) // 2
                    pending.extend([(mid+1, stop, cap), (start, mid, cap)])
                elif cap < 50000:
                    pending.append((start, stop, 50000))
                else:
                    raise Gap(start)
            else:
                yield start, stop, rows
        lo = end + 1
